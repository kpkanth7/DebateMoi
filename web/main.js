import {setupLineup} from './lineup.js';

const $ = id => document.getElementById(id);
const stages = ['Opening', 'Rebuttal', 'Closing'];
const phases = ['opening', 'rebuttal', 'closing'];
const active = d => ['ready', 'working', 'stopping'].includes(d?.status);
const titles = {pro:'Pro', con:'Con'};
let current, credentials, generation = 0, replay = 0, noticeTimer;
let mode = 'default', canStart = false, starting = false, preview = false;
const lineup = setupLineup(startDebate, home);
const escape = value => String(value ?? '').replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
const button = (action, text, cls='') =>
  `<button class="${cls}" data-action="${action}">${text}</button>`;
const expirationDate = new Intl.DateTimeFormat(undefined, {
  year:'numeric', month:'short', day:'numeric', hour:'numeric', minute:'2-digit', timeZoneName:'short'
});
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
    const modePicker = $('debate-mode');
    const customAvailable = info.custom_available && await lineup.prepare();
    if (modePicker.hidden && customAvailable &&
        new URLSearchParams(location.search).get('mode') === 'custom') mode = 'custom';
    modePicker.hidden = !customAvailable;
    if (modePicker.hidden) mode = 'default';
    preview = info.preview === true;
    $('allowance').textContent = preview ? 'Offline preview · Written speeches' : info.available ?
      `${info.remaining} of 3 starts left today · Topics are sent to providers and saved` : 'Live debates unavailable. Samples are free.';
    canStart = Boolean(info.available && info.remaining);
    updateEntry();
  } catch {
    $('allowance').textContent = 'Live service unavailable. Try a sample below.';
    canStart = false;
    updateEntry();
  }
}
function updateEntry() {
  const custom = mode === 'custom';
  $('debate-mode').querySelector(`[value="${mode}"]`).checked = true;
  $('debate-mode').disabled = starting || !$('reader').hidden;
  $('mode-summary').textContent = custom ?
    'Choose speakers for both sides. Follow five rounds, then see which arguments persuaded the judge.' :
    'Two AI speakers take opposite sides. Follow three rounds, then see which arguments persuaded the judge.';
  $('start-label').textContent = custom ? 'Choose debaters' : 'Start debate';
  $('start').disabled = starting || !canStart;
  lineup.setAvailability(canStart, starting);
}
$('debate-mode').addEventListener('change', event => {
  mode = event.target.value;
  if (!$('lineup').hidden) home();
  updateEntry();
});
const secret = () => btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(32))))
  .replaceAll('+','-').replaceAll('/','_').replaceAll('=','');
function showReader() {
  $('home').hidden = true;
  $('lineup').hidden = true;
  $('reader').hidden = false;
  $('debate-mode').disabled = true;
}
function home() {
  generation++;
  current = credentials = null;
  replay = 0;
  sessionStorage.removeItem('view');
  $('reader').hidden = true;
  $('reader').replaceChildren();
  $('lineup').hidden = true;
  $('home').hidden = false;
  updateEntry();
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
  if (!canStart || starting || !$('motion').reportValidity()) return;
  const topic = $('motion').value.trim();
  if (mode === 'custom') {
    $('home').hidden = true;
    lineup.open(topic);
    return;
  }
  await startDebate(topic);
};
async function startDebate(topic, teams) {
  if (!canStart || starting || (teams && $('debate-mode').hidden)) return;
  // A lost start response can be retried with exactly the same capabilities.
  let payload = JSON.parse(sessionStorage.getItem('pending') || 'null');
  if (payload?.topic !== topic || JSON.stringify(payload.lineup) !== JSON.stringify(teams)) {
    payload = {topic, code:secret(), owner:secret(), previous:sessionStorage.getItem('last')};
    if (teams) payload.lineup = teams;
  }
  sessionStorage.setItem('pending', JSON.stringify(payload));
  starting = true;
  updateEntry();
  const g = ++generation;
  try {
    const result = await api('start', payload);
    sessionStorage.removeItem('pending');
    sessionStorage.setItem('last', payload.code);
    if (g !== generation) return;
    $('motion').value = '';
    count();
    openRun({code:payload.code, owner:payload.owner}, result);
  } catch (error) {
    if (g === generation) notify(error.message);
    allowance();
  } finally {
    starting = false;
    updateEntry();
  }
}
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
      if (next.revision >= current.revision && (next.revision !== current.revision ||
          next.status !== current.status || next.stage !== current.stage ||
          next.turns.length !== current.turns.length)) display(next);
    } catch {
      if (g === generation) showLiveStatus(current, true);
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
function phaseIndex(turn) {
  const index = phases.indexOf(turn.phase);
  return index < 0 ? Math.min(stages.length - 1, Math.max(0, turn.round - 1)) : index;
}
function turnHtml(turn, animate) {
  const side = turn.side === 'con' ? 'con' : 'pro';
  return `<article tabindex="-1" id="${escape(turn.id)}" class="speech ${side}${animate ? ' speech-new' : ''}">
    <header class="speech-header"><h3>${escape(turn.speaker || titles[side])}</h3>
    ${turn.speaker ? `<span class="speech-side">${titles[side]}</span>` : ''}</header>
    <p>${escape(turn.text)}</p></article>`;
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
function readerFrame(data) {
  const info = data.sample ? 'Sample debate · Written example · No model calls' :
    `${escape(data.speaker || 'Saved debate')} · ${escape(data.judge || 'Judge unavailable')}${data.reference ? ' · '+escape(data.reference) : ''}`;
  $('reader').innerHTML = `<div class="actions">
    <button id="reader-home" data-action="home">Leave debate</button>
    ${credentials ? button('code','Recovery code','push') : ''}
    <button class="primary" id="reader-export" data-action="export" hidden>Download PDF</button>
    </div><h1 id="reader-title" tabindex="-1">${escape(data.topic)}</h1><p class="meta">${info}</p>
    <div class="reading-grid">
      <aside id="reader-rail" class="reader-rail" aria-label="Debate navigation">
        <div id="reader-live" class="reader-live" hidden>
          <div class="live-status" role="status" aria-atomic="true" tabindex="-1">
            <p id="live-stage" class="live-stage"></p><p id="live-speaker" class="live-speaker"></p>
          </div>
          <button id="reader-stop" data-action="cancel">Stop debate</button>
          <button id="reader-reconnect" data-action="retry" hidden>Reconnect</button>
        </div>
        <nav id="reader-nav" class="jump" aria-label="Debate sections" hidden>
          <a id="reader-latest" hidden>Latest speech</a>
        </nav>
      </aside>
      <div class="reader-text">
        <p id="reader-help" class="reader-help" hidden></p>
        <p id="reader-ended" class="context" hidden></p>
        <div id="reader-questions" class="context" hidden></div>
        <div id="reader-verdict"></div>
        <div id="reader-transcript"></div>
        <div id="reader-replay" class="actions replay" hidden></div>
        <details id="reader-usage" hidden><summary>Model usage</summary><p></p></details>
      </div>
    </div>`;
  $('reader-help').textContent = credentials?.owner ?
    'Keep this tab open to continue. Refreshing reconnects to the last saved speech.' :
    'Read-only view. The original tab controls this debate.';
}
function liveStatus(data, disconnected) {
  if (disconnected) return {label:'Connection lost', message:'Reconnect to check the saved debate.'};
  if (data.status === 'stopping') return {label:'Stopping', message:'The current request may still be billed.'};
  if (data.status === 'complete') {
    return data.scores ?
      {label:'Verdict ready', message:'Read the decision and cited arguments.'} :
      {label:'Verdict unavailable', message:'All accepted speeches are saved.'};
  }
  if (!active(data)) {
    return {label:data.status === 'cancelled' ? 'Debate stopped' : 'Debate interrupted',
      message:'Accepted speeches are saved.'};
  }
  if (data.stage === 'plan') return {label:'Preparing', message:'Setting up the motion'};
  if (data.stage === 'judge') return {label:'Judging', message:'The judge is weighing the arguments.'};

  const turn = data.current_turn || {
    side: data.stage === 'con_agent' ? 'con' : 'pro',
    round: Math.floor(data.turns.length / 2) + 1
  };
  const index = phaseIndex(turn);
  const side = titles[turn.side];
  const speaker = turn.speaker ? `${turn.speaker} (${side})` : side;
  const waiting = data.status === 'ready' && !credentials?.owner;
  return {
    label: stages[index],
    message: waiting ? `Up next: ${speaker}` : `${speaker} is ${['opening', 'responding', 'closing'][index]}.`,
    side: turn.side
  };
}
function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}
function showLiveStatus(data, disconnected=false) {
  const live = active(data);
  const livePanel = $('reader-live');
  const showStatus = live || !livePanel.hidden;
  livePanel.hidden = !showStatus;
  $('reader-rail').classList.toggle('reader-rail-live', showStatus);
  $('reader-help').hidden = !live;
  if (!showStatus) return;
  const status = liveStatus(data, disconnected);
  const previouslyFocused = document.activeElement;
  livePanel.dataset.side = status.side || '';
  setText($('live-stage'), status.label);
  setText($('live-speaker'), status.message);
  $('reader-reconnect').hidden = !disconnected;
  $('reader-stop').hidden = !live || disconnected || !credentials?.owner || data.status === 'stopping';
  if (livePanel.contains(previouslyFocused) && previouslyFocused.hidden) {
    livePanel.querySelector('.live-status').focus({preventScroll:true});
  }
}
function updateTranscript(turns, animate) {
  for (const turn of turns) {
    if ($(turn.id)) continue;
    const index = phaseIndex(turn);
    const id = 'round-'+(index+1);
    if (!$(id)) {
      $('reader-transcript').insertAdjacentHTML('beforeend',
        `<section class="speech-stage" id="${id}" aria-labelledby="${id}-title" tabindex="-1">
        <h2 id="${id}-title">${stages[index]}</h2><div class="speeches"></div></section>`);
      $('reader-latest').insertAdjacentHTML('beforebegin', `<a href="#${id}">${stages[index]}</a>`);
    }
    const pairId = 'exchange-'+turn.round;
    if (!$(pairId)) {
      const label = turn.phase === 'rebuttal' ? `<h3 class="exchange-label">Round ${turn.round}</h3>` : '';
      $(id).lastElementChild.insertAdjacentHTML('beforeend',
        `<div class="speech-pair" id="${pairId}">${label}</div>`);
    }
    $(pairId).insertAdjacentHTML('beforeend', turnHtml(turn, animate));
  }
}
function showVerdict(data) {
  $('reader-verdict').innerHTML = scorecard(data.scores);
  $('reader-nav').insertAdjacentHTML('afterbegin', '<a href="#verdict">Verdict</a>');
  for (const turn of data.turns) {
    const text = $(turn.id)?.lastElementChild;
    if (!text) continue;
    const matches = (data.scores?.sources || [])
      .filter(source => source.target === turn.id && source.quote)
      .map(({quote}) => ({start:turn.text.indexOf(quote), length:quote.length}))
      .filter(match => match.start >= 0)
      .sort((a, b) => a.start-b.start);
    if (!matches.length) continue;
    let offset = 0, highlighted = '';
    for (const {start, length} of matches) {
      if (start < offset) continue;
      highlighted += escape(turn.text.slice(offset, start)) +
        '<mark>'+escape(turn.text.slice(start, start+length))+'</mark>';
      offset = start+length;
    }
    text.innerHTML = highlighted + escape(turn.text.slice(offset));
  }
}
function display(data, fresh=false) {
  const previous = fresh ? null : current;
  current = data;
  showReader();
  if (fresh) readerFrame(data);

  const live = active(data);
  const finished = data.status === 'complete';
  const showDecision = finished && (!replay || replay === 4);
  const turns = data.turns.filter(turn => !replay || phaseIndex(turn) < replay)
    .sort((a, b) => a.round-b.round || (a.sequence ?? Number(a.side === 'con')) -
      (b.sequence ?? Number(b.side === 'con')));
  updateTranscript(turns, Boolean(previous && active(previous) && !replay && turns.length > previous.turns.length));
  if (showDecision && !$('verdict')) showVerdict(data);
  showLiveStatus(data);

  setText($('reader-home'), live ? 'Leave debate' : 'New debate');
  $('reader-export').hidden = !finished || data.exportable === false;
  $('reader-ended').hidden = live || finished;
  setText($('reader-ended'), data.detail || (data.status === 'cancelled' ?
    'Debate stopped. Accepted speeches are saved.' : 'This debate stopped early. Only accepted speeches are shown.'));
  $('reader-questions').hidden = !data.questions.length;
  if (JSON.stringify(previous?.questions) !== JSON.stringify(data.questions)) {
    $('reader-questions').innerHTML = '<strong>Shared questions</strong>'+data.questions.map(q=>'<p>'+escape(q)+'</p>').join('');
  }
  const latest = $('reader-latest');
  latest.hidden = !live || !turns.length;
  if (!latest.hidden) latest.setAttribute('href', '#'+turns.at(-1).id);
  $('reader-nav').hidden = !turns.length && !showDecision;
  $('reader-replay').hidden = !replay || replay === 4;
  if (replay && replay < 4) {
    $('reader-replay').innerHTML = button('next',replay===3?'Reveal verdict':'Read '+stages[replay].toLowerCase(),'primary')+
      (replay<3?button('finish','Skip to verdict'):'');
  }
  const usage = data.usage;
  $('reader-usage').hidden = !usage.requests;
  if (usage.requests) setText($('reader-usage').lastElementChild,
    `${usage.requests} requests · ${usage.input} input and ${usage.output} output tokens · Estimated $${(usage.charged/1e9).toFixed(5)}.`+
    (usage.uncertain ? ' Includes reservations for unconfirmed usage.' : ''));
  if (fresh) {
    $('reader-title').focus({preventScroll:true});
    window.scrollTo(0,0);
  }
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
    case 'about': {
      const format = mode === 'custom' ?
        '<p>Enter a topic, then choose one to three debaters for each side. The first speaker on each team opens. The teams exchange three rebuttals per side, then each sends one closer.</p>' :
        '<p>Two AI speakers draw different debating styles. They take turns opening, rebutting and closing. Each can respond to the latest opposing speech, revisit earlier points or develop their own case.</p>';
      const scores = '<p>The judge reads the full transcript. Scores reward logic, evidence, rebuttal, rhetoric, honesty and originality. Equal totals produce a draw.</p>';
      const usage = preview ?
        '<p>This preview uses written speeches and makes no model requests.</p>' :
        '<p>Live motions go to the model providers and are saved with the transcript. Avoid sensitive details. Some comparisons use an extra request for shared questions. You have up to three starts per UTC day, subject to the shared budget.</p><p>Sample debates are written examples and cost no model requests.</p>';
      dialog('How it works', format + scores + usage);
      break;
    }
    case 'recover':
      if (active(current) && credentials?.owner) return notify('Stop this debate before opening another.');
      dialog('Open a saved debate','<form id="recover-form"><label for="key">Private recovery code</label><input id="key" required autocomplete="off" spellcheck="false" maxlength="43"><p>Anyone with a valid code can read the saved transcript. New hosted debates are saved for 30 days.</p><button class="primary">Open debate</button></form>');
      $('recover-form').onsubmit=async e=>{
        e.preventDefault();
        const code=$('key').value.trim();
        try {const data=await api('read',{code}); $('dialog').close(); openRun({code},data);}
        catch(error){$('dialog-error').textContent=error.message;}
      }; break;
    case 'code': {
      const expires = current.expires_at;
      const deadline = expires ? `<p>Expires <time datetime="${escape(expires)}">${escape(expirationDate.format(new Date(expires)))}</time>. The saved debate is deleted after expiration.</p>` : '';
      dialog('Save your recovery code', '<p>Anyone with a valid code can read the saved debate. Keep it private. It cannot restart a stopped run.</p>' +
        `<code>${escape(credentials.code)}</code>` + deadline + button('copy','Copy code','primary'));
      break;
    }
    case 'copy': await navigator.clipboard.writeText(credentials.code); $('dialog-error').textContent='Copied.'; break;
    case 'cancel': {
      const g = generation, data = await api('cancel', credentials);
      if (g === generation && data.revision >= current.revision && active(current)) display(data);
      break;
    }
    case 'retry': {
      const g = ++generation;
      const data = await api('read', {code:credentials.code});
      if (g !== generation) break;
      display(data);
      if (active(data)) drive(g);
      break;
    }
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
  if(!b?.dataset.sample && !b?.dataset.action) return;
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
