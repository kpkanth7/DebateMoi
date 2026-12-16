"""Same-origin HTTP entry point. Run with uvicorn api:app --no-proxy-headers."""

from contextlib import asynccontextmanager
import hashlib
from ipaddress import ip_address
import os
import sqlite3

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

import providers
import sessions
import spending
import storage
from pdf_export import generate_debate_pdf
from results import WEB, sample_state

@asynccontextmanager
async def lifespan(app):
    load_dotenv()
    try:
        yield
    finally:
        storage.close()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


def error(status, message):
    return JSONResponse({"detail": message}, status_code=status)


def azure_hostname():
    name = os.getenv("CONTAINER_APP_NAME")
    suffix = os.getenv("CONTAINER_APP_ENV_DNS_SUFFIX")
    return f"{name}.{suffix}".lower() if name and suffix else None


@app.middleware("http")
async def security(request: Request, call_next):
    hostname = azure_hostname()
    if hostname:
        # Only the managed ingress can access the container port.
        # It overwrites X-Forwarded-Proto and appends the sender IP.
        if request.headers.get("host", "").lower() != hostname:
            return error(403, "Unrecognized host.")
        if request.headers.get("x-forwarded-proto") != "https":
            return error(403, "An HTTPS connection is required.")
        expected_origin = f"https://{hostname}"
    elif request.url.hostname in {"localhost", "127.0.0.1", "::1", "testserver"}:
        expected_origin = f"{request.url.scheme}://{request.headers.get('host')}"
    else:
        return error(403, "Unrecognized host.")
    origin = request.headers.get("origin")
    if origin and origin != expected_origin:
        return error(403, "Cross-origin requests are disabled.")
    if request.method == "POST":
        if (request.headers.get("x-debatemoi") != "1" or
                request.headers.get("content-type", "").split(";")[0] != "application/json"):
            return error(403, "Use the debate client.")
        size = request.headers.get("content-length", "")
        if not size.isdigit() or len(size) > 5 or int(size) > 4096:
            return error(413, "Request too large.")
    response = await call_next(request)
    response.headers.update({
        "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store" if request.url.path.startswith("/api/") else "no-cache",
    })
    return response


def visitor(request):
    address = request.client.host
    if azure_hostname():
        address = request.headers.get("x-forwarded-for", "").rsplit(",", 1)[-1].strip()
        try:
            address = str(ip_address(address))
        except ValueError:
            raise sessions.SessionError(400, "The ingress could not identify this request.") from None
    return hashlib.sha256(address.encode()).hexdigest()


def custom_available():
    backend = storage.mode()
    return backend == "cosmos" if azure_hostname() else backend in ("sqlite", "cosmos")


@app.get("/api/allowance")
def allowance(request: Request):
    custom = custom_available()
    try:
        remaining = sessions.remaining(visitor(request))
        providers.preflight(providers.SPEAKER)
    except (sqlite3.Error, spending.BudgetBlocked, storage.StorageUnavailable, sessions.SessionError):
        return {"available": False, "remaining": 0, "custom_available": custom}
    return {"available": True, "remaining": remaining, "custom_available": custom}


@app.post("/api/{action}")
def operation(action: str, body: dict, request: Request):
    code, owner = body.get("code"), body.get("owner")
    try:
        if action == "export":
            kind = body.get("kind")
            if kind not in ("brief", "full"):
                return error(400, "Choose a decision brief or full transcript.")
            if "sample" in body:
                if body["sample"] not in ("bus", "week", "phone"):
                    return error(404, "Sample unavailable.")
                state = sample_state(body["sample"])
            else:
                state = sessions.read(code, export=True)
            return Response(generate_debate_pdf(state, brief=kind == "brief"), media_type="application/pdf",
                            headers={"Content-Disposition": f'attachment; filename="DebateMoi-{kind}.pdf"'})
        if action == "start":
            if not isinstance(body.get("topic"), str):
                return error(400, "Enter a motion.")
            if "lineup" in body:
                if not custom_available():
                    return error(403, "Custom debates require durable storage on the hosted app.")
                if not isinstance(body["lineup"], dict):
                    return error(400, "Choose a lineup for Custom.")
            sessions.start(body["topic"], code, owner, visitor(request), body.get("previous"),
                           lineup=body.get("lineup"))
        elif action == "advance":
            if type(body.get("revision")) is not int:
                return error(400, "Missing debate revision.")
            sessions.advance(code, owner, body["revision"])
        elif action == "cancel":
            sessions.cancel(code, owner)
        elif action != "read":
            return error(404, "Unknown action.")
        return sessions.read(code)
    except sessions.SessionError as exc:
        return error(exc.status, str(exc))
    except spending.BudgetBlocked as exc:
        return error(429, str(exc))
    except (sqlite3.Error, storage.StorageUnavailable):
        return error(503, "Storage is temporarily unavailable. Keep your recovery code.")
    except Exception:
        return error(500, "The request could not finish. Reopen the saved debate to check progress.")


app.mount("/", StaticFiles(directory=WEB, html=True), name="web")
