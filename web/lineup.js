const sides = ['pro', 'con'];
const labels = {pro:'Pro', con:'Con'};
const element = id => document.getElementById(id);
const escape = value => String(value).replace(/[&<>"']/g, char =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[char]);

export function setupLineup(onStart, onBack) {
  const panel = element('lineup');
  const form = element('lineup-form');
  const cards = element('profiles');
  const teams = {pro:[], con:[]};
  let size = 1, topic = '', busy = false, available = false;

  const names = {};
  let picks = [];
  let preparation;
  const ready = () => sides.every(side => teams[side].length === size);

  function update() {
    for (const side of sides) {
      const roster = teams[side];
      const team = element('team-'+side);
      team.innerHTML = Array.from({length:size}, (_, index) => {
        const id = roster[index];
        const opener = index === 0 ? '<small>Opens</small>' : '';
        if (!id) return `<li class="empty-slot"><span>Choose a debater</span>${opener}</li>`;
        const promote = index > 0 ? `
          <button class="link" type="button" data-promote="${id}" aria-label="Make ${names[id]} the ${labels[side]} opener">Make opener</button>` : '';
        return `<li><span>${names[id]}</span>${opener}${promote}</li>`;
      }).join('');
    }
    for (const pick of picks) {
      const roster = teams[pick.dataset.side];
      const selected = roster.includes(pick.dataset.pick);
      pick.setAttribute('aria-pressed', String(selected));
      pick.disabled = busy || (!selected && roster.length === size);
    }
    form.querySelector('.roster-size').disabled = busy;
    for (const promote of form.querySelectorAll('[data-promote]')) promote.disabled = busy;
    element('lineup-count').textContent = ready() ?
      `${size * 2} speakers ready · 5 rounds` :
      `Pro ${teams.pro.length}/${size} · Con ${teams.con.length}/${size}`;
    element('start-custom').disabled = busy || !available || !ready();
  }

  form.addEventListener('change', event => {
    if (event.target.name !== 'size') return;
    size = Number(event.target.value);
    for (const side of sides) teams[side].splice(size);
    update();
  });
  cards.addEventListener('click', event => {
    const pick = event.target.closest('[data-pick]');
    if (!pick || pick.disabled) return;
    const {side, pick:id} = pick.dataset;
    const roster = teams[side];
    const index = roster.indexOf(id);
    if (index >= 0) roster.splice(index, 1);
    else if (roster.length < size) roster.push(id);
    update();
  });
  for (const side of sides) {
    element('team-'+side).addEventListener('click', event => {
      const promote = event.target.closest('[data-promote]');
      if (!promote || promote.disabled) return;
      const id = promote.dataset.promote;
      const roster = teams[side];
      roster.splice(roster.indexOf(id), 1);
      roster.unshift(id);
      update();
      element('team-'+side).closest('section').querySelector('h2').focus();
    });
    element('team-'+side).closest('section').querySelector('h2').tabIndex = -1;
  }
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!busy && available && ready()) onStart(topic, {pro:[...teams.pro], con:[...teams.con]});
  });
  element('edit-motion').addEventListener('click', onBack);

  return {
    prepare() {
      preparation ??= fetch('/personas.json').then(response => {
        if (!response.ok) throw Error('Debater profiles are unavailable.');
        return response.json();
      }).then(profiles => {
        cards.innerHTML = profiles.map(({id, name, approach, description, voice}) => {
          names[id] = escape(name);
          return `<article class="profile">
            <h3>${names[id]}</h3><p class="profile-approach">${escape(approach)}</p>
            <p>${escape(description)}</p><p class="profile-voice"><strong>Voice</strong> ${escape(voice)}</p>
            <div class="profile-sides">${sides.map(side => `
              <button type="button" class="pick-${side}" data-pick="${escape(id)}" data-side="${side}"
                aria-label="${names[id]} for ${labels[side]}" aria-pressed="false">${labels[side]}</button>`).join('')}
            </div>
          </article>`;
        }).join('');
        picks = [...cards.querySelectorAll('button')];
        return true;
      }).catch(() => {
        preparation = null;
        return false;
      });
      return preparation;
    },
    open(motion) {
      topic = motion;
      element('lineup-motion').textContent = motion;
      update();
      panel.hidden = false;
      element('lineup-title').focus({preventScroll:true});
      window.scrollTo(0,0);
    },
    setAvailability(canStart, starting) {
      if (available === canStart && busy === starting) return;
      available = canStart;
      busy = starting;
      if (!panel.hidden) update();
    }
  };
}
