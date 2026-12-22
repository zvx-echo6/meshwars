/*
 * MeshWars: /add-community, the "add your community" form.
 *
 * GET /api/account decides which view shows: signed out, signed in
 * without a player, or the form. The form posts to
 * POST /api/communities/request (app/community_requests.py), which does
 * all the real checking; this only shows the fields a feed type uses.
 *
 * SECURITY: everything from the server is written with textContent or
 * as an option label, never innerHTML.
 */
(function () {
  const $ = (id) => document.getElementById(id);

  const KINDS = {
    mc: [['corescope', 'CoreScope'], ['beacon', 'Beacon']],
    mt: [['meshview', 'Meshview'], ['mqtt', 'MQTT broker'],
         ['mqtt_meshtastic', 'The official Meshtastic MQTT server']],
  };
  const DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
  const ADDRESS_EXAMPLES = {
    corescope: 'https://corescope.example.org',
    beacon: 'https://beacon.example.org',
    meshview: 'https://meshview.example.org',
    mqtt: 'mqtt://broker.example.org:1883',
  };

  // frontend/account.js sends a signed-in player back here while this is
  // fresh. Only a time is stored; the destination is fixed over there.
  function rememberReturn() {
    try { localStorage.setItem('mwReturnToAddCommunity', String(Date.now())); } catch (e) {}
  }
  $('ac-signin').addEventListener('click', rememberReturn);
  $('ac-join').addEventListener('click', rememberReturn);

  function option(value, label) {
    const o = document.createElement('option');
    o.value = value;
    o.textContent = label;
    return o;
  }

  function hourLabel(h) {
    if (h === 24) return 'midnight';
    return (h % 12 || 12) + (h < 12 ? 'am' : 'pm');
  }

  function protocol() {
    return document.querySelector('input[name="protocol"]:checked').value;
  }

  function fillKinds() {
    $('ac-kind').replaceChildren(...KINDS[protocol()].map(([v, l]) => option(v, l)));
  }

  function refresh() {
    const kind = $('ac-kind').value;
    $('ac-new').hidden = $('ac-community').value !== 'new';
    $('ac-net').hidden = !$('ac-wants-net').checked;
    $('ac-note-legend').textContent = ($('ac-wants-net').checked ? '5' : '4') + '. Anything else?';
    document.querySelectorAll('[data-kinds]').forEach((node) => {
      node.hidden = !node.dataset.kinds.split(' ').includes(kind);
    });
    $('ac-connector').placeholder = ADDRESS_EXAMPLES[kind] || '';
    $('ac-channel-field').hidden = protocol() !== 'mc';
    $('ac-hashtag-field').hidden = protocol() !== 'mt';
  }

  function setupFields(communities) {
    const select = $('ac-community');
    select.replaceChildren(option('', 'Choose your community'),
      ...communities.map((c) => option(String(c.id), c.name)),
      option('new', 'Add a new one'));
    if (!communities.length) select.value = 'new';

    $('ac-weekday').replaceChildren(option('', 'Choose a day'), ...DAYS.map((d, i) => option(String(i), d)));
    for (let h = 0; h < 24; h++) {
      $('ac-start').appendChild(option(String(h), hourLabel(h)));
      // The stored end hour runs through :59, so it reads as the next hour.
      $('ac-end').appendChild(option(String(h), hourLabel(h + 1)));
    }
    $('ac-start').value = '18';
    $('ac-end').value = '20';

    let zones = [];
    try { zones = Intl.supportedValuesOf('timeZone'); } catch (e) {}
    $('ac-timezones').replaceChildren(...zones.map((z) => option(z, z)));
    try { $('ac-timezone').value = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (e) {}

    fillKinds();
    $('ac-form').addEventListener('change', (e) => {
      if (e.target.name === 'protocol') fillKinds();
      refresh();
    });
    refresh();
  }

  function payload() {
    const kind = $('ac-kind').value;
    const mqtt = kind === 'mqtt' || kind === 'mqtt_meshtastic';
    const net = $('ac-wants-net').checked;
    const picked = $('ac-community').value;
    const value = (id) => $(id).value.trim();
    const body = {
      community_id: picked === 'new' ? null : Number(picked),
      wants_net: net,
      wants_confirm: $('ac-wants-confirm').checked,
      kind: kind,
      connector_url: kind === 'mqtt_meshtastic' ? '' : value('ac-connector'),
      note: value('ac-note'),
    };
    if (picked === 'new') {
      body.name = value('ac-name');
      body.region = value('ac-region');
      body.url = value('ac-url');
      body.contact_url = value('ac-contact');
    }
    if (mqtt) {
      body.topic_root = value('ac-topic');
      body.channel = value('ac-mqtt-channel');
      body.channel_key = value('ac-key');
    }
    if (kind === 'mqtt') {
      body.broker_username = value('ac-user');
      body.broker_password = $('ac-pass').value;
    }
    if (net) {
      body.weekday = $('ac-weekday').value === '' ? null : Number($('ac-weekday').value);
      body.start_hour = Number($('ac-start').value);
      body.end_hour = Number($('ac-end').value);
      body.timezone = value('ac-timezone');
      if (protocol() === 'mc') body.channel = value('ac-channel');
      else body.hashtag = value('ac-hashtag');
    }
    return body;
  }

  function showError(message) {
    const box = $('ac-error');
    box.textContent = message;
    box.hidden = !message;
  }

  let sending = false;
  $('ac-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    if (sending) return;
    showError('');
    if ($('ac-community').value === '') return showError('Pick your community, or add a new one.');
    sending = true;
    $('ac-send').disabled = true;
    try {
      const res = await fetch('/api/communities/request', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload()),
      });
      let data = null;
      try { data = await res.json(); } catch (err) {}
      if (res.ok) {
        $('ac-form').hidden = true;
        $('ac-done').hidden = false;
        $('ac-done').focus();
        window.scrollTo(0, 0);
        return;
      }
      showError(res.status === 401 ? 'You are signed out. Sign in again in another tab, then press Send.'
        : (data && data.error) || 'Something went wrong. Try again in a moment.');
    } catch (err) {
      showError('Could not reach the server. Check your connection and try again.');
    }
    sending = false;
    $('ac-send').disabled = false;
  });

  async function load() {
    let account = null;
    try {
      const res = await fetch('/api/account');
      if (res.ok) account = await res.json();
      else if (res.status !== 401) throw new Error('account');
      if (account && account.player) {
        const list = await fetch('/api/communities/options');
        if (!list.ok) throw new Error('options');
        setupFields(await list.json());
      }
    } catch (err) {
      $('ac-loading').textContent = 'Could not load the form. Refresh the page to try again.';
      return;
    }
    $('ac-loading').hidden = true;
    $(!account ? 'ac-signed-out' : account.player ? 'ac-form' : 'ac-no-player').hidden = false;
  }
  load();
})();
