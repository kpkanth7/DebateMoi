const $ = id => document.getElementById(id);
const stages = ['Opening', 'Rebuttal', 'Closing'];
const active = d => ['ready', 'working', 'stopping'].includes(d?.status);
const titles = {pro:'Pro', con:'Con'};
let current, credentials, generation = 0, replay = 0, noticeTimer;
const escape = value => String(value ?? '').replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
const button = (action, text, cls='') =>
  `<button class="${cls}" data-action="${action}">${text}</button>`;
const media = matchMedia('(prefers-color-scheme: dark)');
function theme() {
  const choice = $('theme').value;
  document.documentElement.dataset.theme = choice === 'system' ? (media.matches ? 'dark' : 'light') : choice;
  $('theme-icon').setAttribute('href', '#' + choice);
}
$('theme').value = localStorage.getItem('theme') || 'system';
$('theme').onchange = () => { localStorage.setItem('theme', $('theme').value); theme(); };
media.addEventListener('change', theme);
theme();

function notify(message) {
  clearTimeout(noticeTimer);
  $('notice').textContent = message;
  noticeTimer = setTimeout(() => $('notice').textContent = '', 8500);
}
function dialog(title, body) {
  $('dialog-error').textContent = '';
  $('dialog-body').innerHTML = `<h2 id="dialog-title">${title}</h2>${body}`;
  if (!$('dialog').open) $('dialog').showModal();
  $('dialog').querySelector('input, #dialog-body button')?.focus();
}
async function api(path, data, pdf=false) {
  const response = await fetch('/api/' + path, {
    method:data ? 'POST' : 'GET', cache:'no-store',
    headers:{'Content-Type':'application/json','X-DebateMoi':'1'},
    body:data ? JSON.stringify(data) : undefined
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw Error(typeof error.detail === 'string' ? error.detail : 'Request failed. Please try again.');
  }
  return pdf ? response.blob() : response.json();
}
async function allowance() {
  try {
    const info = await api('allowance');
    $('allowance').textContent = info.available ?
      `${info.remaining} of 3 starts left today · Topics are sent to providers and saved` : 'Live debates unavailable. Samples are free.';
    $('start').disabled = !info.available || !info.remaining;
  } catch {
    $('allowance').textContent = 'Live service unavailable. Try a sample below.';
    $('start').disabled = true;
  }
}
const secret = () => btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(32))))
  .replaceAll('+','-').replaceAll('/','_').replaceAll('=','');
function showReader() {
  $('home').hidden = true;
  $('reader').hidden = false;
}
function home() {
  generation++;
  current = credentials = null;
  replay = 0;
  sessionStorage.removeItem('view');
  $('reader').hidden = true;
  $('reader').replaceChildren();
  $('home').hidden = false;
  $('motion').focus();
  allowance();
}
function count() {
  $('limit').textContent = $('motion').value.length + '/200';
  $('motion').setCustomValidity($('motion').value.trim() ? '' : 'Enter a debate topic.');
}
$('motion').oninput = count;
const ideas = ['Should cities make public transit free?', 'Should the four-day workweek be standard?',
  'Should phones be banned in classrooms?', 'Should museums return disputed artifacts?',
  'Should universities replace exams with projects?', 'Should every city have a car-free center?'];
let idea = 0;
$('motion-form').onsubmit = async event => {
  event.preventDefault();
  count();
  if (!$('motion').reportValidity()) return;
  const topic = $('motion').value.trim();
  // A lost start response can be retried with exactly the same capabilities.
  let payload = JSON.parse(sessionStorage.getItem('pending') || 'null');
  if (payload?.topic !== topic) payload = {topic, code:secret(), owner:secret(), previous:sessionStorage.getItem('last')};
  sessionStorage.setItem('pending', JSON.stringify(payload));
  $('start').disabled = true;
  const g = ++generation;
  try {
    const result = await api('start', payload);
    sessionStorage.removeItem('pending');
    sessionStorage.setItem('last', payload.code);
    if (g !== generation) return;
    $('motion').value = '';
    count();
    openRun({code:payload.code, owner:payload.owner}, result);
  } catch (error) { notify(error.message); allowance(); }
};
function openRun(keys, data) {
  credentials = keys;
  sessionStorage.setItem('view', JSON.stringify(keys));
  replay = 0;
  const g = ++generation;
  display(data, true);
  if (active(data)) drive(g);
}
async function drive(g) {
  while (g === generation && active(current)) {
    try {
      const advance = current.status === 'ready' && credentials.owner;
      if (!advance) await new Promise(resolve => setTimeout(resolve, 1500));
      if (g !== generation) return;
      const next = advance ? await api('advance', {...credentials, revision:current.revision}) :
        await api('read', {code:credentials.code});
      if (g !== generation) return;
      if (next.revision !== current.revision || next.status !== current.status) display(next);
    } catch {
      if (g === generation) {
        $('connection').hidden = false;
        $('connection').focus();
      }
      return;
    }
  }
}
async function sample(id) {
  const g = ++generation;
  const samples = await (await fetch('/samples.json')).json();
  if (generation !== g) return;
  credentials = null;
  sessionStorage.setItem('view', JSON.stringify({sample:id}));
  replay = 1;
  display(samples[id], true);
}
function turnHtml(t, scores) {
  const source = scores?.sources.find(s => s.target === t.id);
  let text = escape(t.text);
  if (source) {
    const q = escape(source.quote);
    text = text.replace(q, () => '<mark>'+q+'</mark>');
  }
  const reply = t.reply ? `<a href="#${t.reply}">Reply to ${titles[t.reply.split('-')[0]]}, round ${t.round-1}</a>` : '';
  return `<article tabindex="-1" id="${t.id}" class="${t.side}"><h3>${titles[t.side]}</h3>${reply}<p>${text}</p></article>`;
}
function scorecard(s) {
  if (!s) return '<section id="verdict" class="decision"><h2>Verdict unavailable</h2><p>The completed arguments are still available to read and export.</p></section>';
  const total = s.rubric === 2 ? 100 : 50;
  const margin = Math.abs(s.pro_total-s.con_total);
  const result = s.winner === 'Draw' ? 'The debate is a draw' :
    `${s.winner} wins${margin ? ' by '+margin+' point'+(margin===1?'':'s') : ' on the tiebreak'}`;
  const rows = Object.entries(s.labels).map(([key,label]) =>
    `<tr><th scope="row">${escape(label)}</th>${['pro','con'].map(side => {
      const value=s[side+'_scores'][key];
      return `<td class="${side}">${value}<meter aria-hidden="true" min="0" max="10" value="${value}"></meter></td>`;
    }).join('')}</tr>`).join('');
  const quotes = s.sources.map(q=>`<blockquote>${escape(q.text)}${q.target ? `<a href="#${q.target}">Read in context</a>` : ''}</blockquote>`).join('');
  return `<section class="decision" id="verdict" tabindex="-1"><h2>${result}</h2>
    <div class="tally" aria-label="Final scores"><span class="pro">Pro <b>${s.pro_total}</b></span><span class="con">Con <b>${s.con_total}</b></span><small>out of ${total}</small></div>
    <div class="summary"><div><h3>What decided it</h3><p class="reason">${escape(s.deciding_factor)}</p>
    <h3>Judge’s reasoning</h3><p class="reason">${escape(s.reasoning)}</p></div>
    <div><h3>Scorecard</h3><table aria-label="Scores by category, out of ten"><thead><tr><th>Category</th><th>Pro</th><th>Con</th></tr></thead>
    <tbody>${rows}</tbody><tfoot><tr><th>Total out of ${total}</th><td>${s.pro_total}</td><td>${s.con_total}</td></tr></tfoot></table>
    <p class="muted">One judge scored this transcript. A different reading can change the result. External claims are unverified.</p></div></div>
    <h3>Key exchanges</h3>${quotes}${button("feedback","Record my take")}</section>`;
}
function elapsed() {
  if (!$('elapsed') || !current?.started) return;
  const seconds=Math.max(0, Math.floor(Date.now()/1000-current.started));
  $('elapsed').textContent=Math.floor(seconds/60)+':'+String(seconds%60).padStart(2,'0');
}
setInterval(elapsed,1000);
function display(data, fresh=false) {
  const focus=document.activeElement?.dataset.action;
  const anchor = fresh ? null : [...document.querySelectorAll('.round')].find(el=>el.getBoundingClientRect().bottom>80 && el.getBoundingClientRect().top<80);
  const offset = anchor?.getBoundingClientRect().top;
  current=data;
  showReader();
  const live=active(data), finished=data.status==='complete', showDecision=finished && (!replay || replay===4);
  const turns=data.turns.filter(t=>!replay || t.round<=replay);
  const rounds=stages.map((title,i)=>{
    const pair=turns.filter(t=>t.round===i+1);
    return pair.length ? `<section class="round" id="round-${i+1}" tabindex="-1"><h2>${title}</h2><div class="pair">${pair.map(t=>turnHtml(t,showDecision ? data.scores : null)).join('')}</div></section>` : '';
  });
  const links=rounds.map((html,i)=>html?`<a href="#round-${i+1}">${stages[i]}</a>`:'').join('');
  const stage=data.stage==='judge'?'Weighing the arguments':data.stage==='plan'?'Preparing the motion':
    `${stages[Math.floor(turns.length/2)] || 'Verdict'} · ${data.stage==='con_agent'?'Con':'Pro'} speaking`;
  const status=data.status==='stopping'?'Stopping after the current request':stage;
  const progress=live?`<div class="progress"><div class="row"><strong role="status">${status}</strong><span id="elapsed"></span></div>
    <progress max="7" value="${turns.length}" aria-label="Debate progress"></progress>
    <p>${credentials.owner?'Keep this tab open to advance. Refreshing reconnects to the last saved step.':'Read-only view. The original tab controls this debate.'}</p>
    ${credentials.owner && data.status!=='stopping'?button('cancel','Stop debate'):''}</div>`:'';
  const actions=finished?button('export','Download PDF','primary'):'';
  const info=data.sample?'Sample debate · Written example · No model calls':`${escape(data.speaker || 'Saved debate')} · ${escape(data.judge || 'Judge unavailable')}${data.reference?' · '+escape(data.reference):''}`;
  const questions=data.questions.length?`<div class="context"><strong>Shared questions</strong>${data.questions.map(q=>'<p>'+escape(q)+'</p>').join('')}</div>`:'';
  const step=replay && replay<4?`<div class="actions replay">${button('next',replay===3?'Reveal verdict':'Read '+stages[replay].toLowerCase(),'primary')}${replay<3?button('finish','Skip to verdict'):''}</div>`:'';
  const usage=data.usage;
  $('reader').innerHTML=`<div class="actions">${button('home',live?'Leave debate':'New debate')}${credentials?button('code','Recovery code','push'):''}${actions}</div>
    <h1>${escape(data.topic)}</h1><p class="meta">${info}</p>
    ${progress}<button id="connection" data-action="retry" hidden>Connection lost. Reconnect</button>
    ${!live&&!finished?`<p class="context">${escape(data.detail || 'This debate stopped early. Only completed arguments are shown.')}</p>`:''}
    ${questions}<nav class="jump" aria-label="Debate sections">${showDecision?'<a href="#verdict">Verdict</a>':''}${links}</nav>
    ${showDecision?scorecard(data.scores):''}${rounds.join('')}${step}
    ${usage.requests?`<details><summary>Model usage</summary>${usage.requests} requests · ${usage.input} input and ${usage.output} output tokens · Estimated $${(usage.charged/1e9).toFixed(5)}. ${usage.uncertain?'Includes reservations for unconfirmed usage.':''}</details>`:''}`;
  elapsed();
  if(anchor && $(anchor.id)) window.scrollBy(0, $(anchor.id).getBoundingClientRect().top-offset);
  if (fresh) { $('main').focus(); window.scrollTo(0,0); }
  else if (focus && !$('dialog').open) $('reader').querySelector('[data-action="'+focus+'"]')?.focus({preventScroll:true});
}
async function download(kind) {
  const body=current.sample?{sample:current.sample,kind}:{code:credentials.code,kind};
  const file=await api('export',body,true);
  const url=URL.createObjectURL(file), a=document.createElement('a');
  a.href=url; a.download='DebateMoi-'+kind+'.pdf'; a.click();
  setTimeout(()=>URL.revokeObjectURL(url),30000);
  $('dialog').close();
}
async function action(name) {
  switch(name) {
    case 'home':
      if (active(current) && credentials?.owner) {
        dialog('Leave this debate?', '<p>Save your recovery code first. Leaving pauses future turns and the read-only code cannot restart them.</p>'+button('stay','Stay here')+' '+button('leave','Stop and leave'));
      } else home();
      break;
    case 'leave': await api('cancel', credentials); $('dialog').close(); home(); break;
    case 'stay': case 'close': $('dialog').close(); break;
    case 'shuffle': $('motion').value=ideas[idea++ % ideas.length]; count(); $('motion').focus(); break;
    case 'about': dialog('How it works','<p>Two AI speakers draw different debating styles. They open independently, respond to the previous round and close. Each sees the same earlier arguments.</p><p>The judge reads all six arguments without the private style instructions. Scores reward logic, evidence, rebuttal, rhetoric, honesty and originality. Equal totals produce a draw.</p><p>Live motions go to the model providers and are saved with the transcript. Avoid sensitive details. Some comparisons use an extra request for shared questions. You have up to three starts per UTC day, subject to the shared budget.</p><p>Sample debates are written examples and cost no model requests.</p>'); break;
    case 'recover':
      if (active(current) && credentials?.owner) return notify('Stop this debate before opening another.');
      dialog('Open a saved debate','<form id="recover-form"><label for="key">Private recovery code</label><input id="key" required autocomplete="off" spellcheck="false" maxlength="43"><p>Anyone with this code can read the saved transcript.</p><button class="primary">Open debate</button></form>');
      $('recover-form').onsubmit=async e=>{
        e.preventDefault();
        const code=$('key').value.trim();
        try {const data=await api('read',{code}); $('dialog').close(); openRun({code},data);}
        catch(error){$('dialog-error').textContent=error.message;}
      }; break;
    case 'code': dialog('Save your recovery code','<p>Anyone with this code can read the saved debate. Keep it private. It cannot restart a stopped run.</p><code>'+escape(credentials.code)+'</code>'+button('copy','Copy code','primary')); break;
    case 'copy': await navigator.clipboard.writeText(credentials.code); $('dialog-error').textContent='Copied.'; break;
    case 'cancel': await api('cancel',credentials); notify('Stopping. A request already in progress may still be billed.'); break;
    case 'retry': openRun(credentials,await api('read',{code:credentials.code})); break;
    case 'next': case 'finish':
      replay=name==='finish'?4:replay+1; display(current);
      $(replay===4?'verdict':'round-'+replay)?.focus(); break;
    case 'feedback': {
      const key='take:'+(current.sample || current.reference);
      if (!current.sample && !current.reference) return notify('Notes are unavailable on this older debate.');
      const saved=JSON.parse(localStorage.getItem(key) || '{}');
      dialog('Your take','<form id="take"><label>Where do you disagree? <select id="category">'+
        ['Overall result',...Object.values(current.scores.labels)].map(c=>'<option>'+escape(c)+'</option>').join('')+
        '</select></label><label>Your reasoning<textarea id="note" maxlength="1000" required></textarea></label>'+
        '<p>Saved only in this browser. Anyone using this browser profile can read it. Your note leaves the judge’s scores unchanged.</p>'+
        '<button class="primary">Save note</button> <button type="button" id="forget">Delete note</button></form>');
      if(saved.category) $('category').value=saved.category;
      $('note').value=saved.text || '';
      $('take').onsubmit=e=>{e.preventDefault();localStorage.setItem(key,JSON.stringify({category:$('category').value,text:$('note').value}));$('dialog').close();notify('Note saved in this browser.');};
      $('forget').onclick=()=>{localStorage.removeItem(key);$('dialog').close();notify('Note deleted.');};
      break;
    }
    case 'export': dialog('Download PDF','<p>The decision brief includes the scorecard and key exchanges. The full transcript adds every round.</p><div class="actions">'+button('brief','Decision brief')+button('full','Full transcript','primary')+'</div>'); break;
    case 'brief': case 'full': await download(name); break;
  }
}
document.addEventListener('click',event=>{
  const b=event.target.closest('button');
  if(!b) return;
  const task=b.dataset.sample?sample(b.dataset.sample):action(b.dataset.action);
  task.catch(error=>{if($('dialog').open) $('dialog-error').textContent=error.message; else notify(error.message);});
});
async function init() {
  allowance();
  const pending=JSON.parse(sessionStorage.getItem('pending') || 'null');
  if(pending){$('motion').value=pending.topic;count();}
  const view=JSON.parse(sessionStorage.getItem('view') || 'null');
  if(!view) return;
  if(view.sample) return sample(view.sample);
  try {openRun(view,await api('read',{code:view.code}));}
  catch {notify('Could not reconnect. Your recovery code is still available.');credentials=view;await action('code');}
}
init();
