/*
 * MeshWars: account page (/account).
 *
 * Talks to GET /api/account, GET /api/account/pending, POST
 * /api/account/pending/link, POST /api/account/link-key, POST
 * /api/join, POST /api/account/logout[-all], GET /auth/providers, and
 * the full set of session-authenticated player/security surfaces this
 * page grew into: GET/POST/DELETE /api/nodes, POST /api/mc/status, GET
 * /api/account/checkin-health, POST /api/checkin/confirm/start, GET
 * /api/checkin/confirm/status, POST /api/checkin/confirm/accept,
 * DELETE /api/checkin/confirm, GET/POST /api/team, GET
 * /api/account/stats, GET /api/account/checkins, GET
 * /api/account/honors, DELETE /api/account/identity/{provider},
 * POST/DELETE /api/account/password, POST /api/account/contact-email,
 * POST /api/account/contact-email/use-identity, POST
 * /api/account/rotate-key, and DELETE /api/account -- all documented in
 * app/account_api.py, app/nodes_api.py, app/mc_api.py,
 * app/checkin_api.py, app/join_api.py, and app/oauth_api.py.
 * Self-contained, same as every other page script in this codebase: no
 * build step, no shared import from another page's script, with one
 * exception -- frontend/signin-email.js, the one every page offering
 * sign-in shares (see that module's own header comment for why, same
 * exception frontend/nav-auth.js already is for the nav bar's
 * signed-in state).
 *
 * All of the routes above except the sign-in ones are session-cookie
 * authenticated with NO X-API-Key header -- see each router's own
 * "allow_session_fallback" note in app/auth.py. That is the whole
 * point of surfacing them here rather than sending someone back to
 * join.html's key-pasting panel: a signed-in visitor never has to
 * paste their key on this page for anything.
 *
 * This page is now ALSO where joining for the first time happens, for
 * an account with no linked player -- see the Player panel's
 * #account-wizard (handleJoinSubmit() below) and
 * app/join_api.py's join() docstring for the full picture. Sign-in
 * used to live on frontend/join.js's own page instead, above the
 * anonymous invite-code flow -- which meant an already-signed-in
 * visitor who followed a "join" link landed on a page asking them to
 * sign in a SECOND time, next to a form still demanding an invite code
 * they'd already cleared a stronger bar than. join.html dropped that
 * panel; this page's own signed-out state (renderSignedOut() below)
 * already covered the identical sign-in UI, so nothing about signing
 * in moved here that wasn't already here -- only joining did.
 *
 * Every player-scoped section below (radios, troubleshooting,
 * check-in health, confirm-my-node, team, stats, check-in history,
 * honors) is gated on session.player_id existing at all -- see
 * applyPlayerGate(). An account with no linked player sees a plain
 * explanation, the Join flow, and the connect-by-key form instead of
 * any of those sections erroring out.
 *
 * PAGE STRUCTURE: this page carries the same sticky contents rail
 * /docs and /rules already had (account.html's
 * .rules-layout/.rules-toc), rather than one long scroll of panels.
 * Unlike those two pages, and unlike /about and /join, it has no
 * search box -- this is a reader's own settings, not something to
 * search. What's specific to THIS page is that its section list isn't
 * fixed: the whole page starts hidden behind #account-content until
 * GET /api/account resolves, and even once it doesn't, an account with
 * no linked player never shows the Radios & troubleshooting or Play
 * groups at all (applyPlayerGate()). Railing the page at load, the way
 * docs.js/rules.js do once and never again, would rail-link straight
 * into an empty or gated-off page. So buildAccountToc() (this page's
 * own rail builder, unlike docs/rules' hand-typed <li> list) is
 * re-run through refreshAccountNav() -- once applyPlayerGate() has
 * just decided what's visible, and again once loadPlayerSections()'s
 * own fetches have actually landed real content. See
 * refreshAccountNav()'s own comment for the exact list of call sites
 * and why each one is there.
 *
 * SECURITY: every dynamic value rendered here (provider labels, masked
 * emails, player name/team, session user-agent/ip, server error text,
 * diagnosis/explanation copy, confirm-my-node candidate names) is set
 * via textContent or an element's .value, never innerHTML -- same rule
 * frontend/join.js's own module docstring states for the same reason.
 * The API key entered in the connect-by-key form, the one POST
 * /api/join's own session-based join returns, and the freshly rotated
 * key rotate-key returns, are each handled the same way
 * frontend/join.js's own module docstring describes for the identical
 * key on the join page: sent/shown exactly once, never stored or
 * logged, and GET /api/account never returns a key at all.
 */

import {
  fetchProviders,
  renderProviderButtons,
  setupEmailSignInForm,
  setupPasswordSignInForm,
  showAuthErrorFromQuery,
  PASSWORD_SIGNIN_AVAILABLE,
} from './signin-email.js?v=20260904-2';

// No local PROVIDER_LABELS map here -- app/oauth.py's PROVIDER_LABELS
// is the single source of truth, and every API response this page
// reads that names a provider (GET /api/account's identities,
// GET /api/account/pending) already carries the label alongside the
// raw name (`label` / `provider_label`), so this page never has to
// guess a display capitalization itself.

// Same seven-team palette every other page script here carries its own
// copy of (join.js, mc.js, map2.js, results.js) -- see join.js's own
// comment on why this is duplicated rather than imported.
const TEAM_COLORS = {
  RED: '#ff4136',
  GREEN: '#2ecc40',
  BLUE: '#3d8bfd',
  PURPLE: '#b10dc9',
  YELLOW: '#ffdc00',
  ORANGE: '#ff8a00',
  PINK: '#ff8ac6',
};
const TEAM_ORDER = Object.keys(TEAM_COLORS);

const PROTOCOL_LABELS = { mt: 'Meshtastic', mc: 'MeshCore' };

// Cached across sections so the page never has to re-fetch a response
// it already has just to swap one field after a mutation -- same
// pattern join.js's lastStatusData/teamStatusData follow.
let lastAccountData = null;
let lastTeamStatus = null;
let pendingSwitchTeam = null;

// Date-only, no time of day (year/month/day) -- the same convention
// frontend/about.js's formatEndsAt() uses. For a fact where only the
// day matters (an identity's Added date, a session's Signed-in date).
function formatDate(ts) {
  if (!ts) return 'unknown';
  try {
    return new Date(ts * 1000).toLocaleDateString(undefined, {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
    });
  } catch (e) {
    return 'unknown';
  }
}

// Same date, plus a minute-precision time -- for a fact where the time
// of day itself is useful (an identity's last-used moment, a session's
// last-seen moment), without the seconds a plain toLocaleString() would
// tack on.
function formatDateTime(ts) {
  if (!ts) return 'unknown';
  try {
    const d = new Date(ts * 1000);
    const date = d.toLocaleDateString(undefined, {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
    });
    const time = d.toLocaleTimeString(undefined, {
      hour: 'numeric',
      minute: '2-digit',
    });
    return `${date}, ${time}`;
  } catch (e) {
    return 'unknown';
  }
}

// Same rounding-to-a-phrase relative time join.js's own copy of this
// uses for the diagnosis sentence's "last heard from" fact.
function relativeTimeFromEpoch(ts) {
  if (!ts) return 'never';
  const deltaSec = Math.max(0, Math.floor(Date.now() / 1000) - ts);
  if (deltaSec < 60) return 'just now';
  const minutes = Math.floor(deltaSec / 60);
  if (minutes < 60) return `${minutes} minute${minutes !== 1 ? 's' : ''} ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} hour${hours !== 1 ? 's' : ''} ago`;
  const days = Math.floor(hours / 24);
  return `${days} day${days !== 1 ? 's' : ''} ago`;
}

// Server-provided next_switch_at (a real unix timestamp, always the
// end of the current month window in settings.checkin_net_timezone --
// see GET /api/team's own docstring in app/join_api.py). Pinned to
// America/Boise rather than the viewer's local zone for the same
// reason join.js's own copy of this pins it: ts is midnight in that
// zone, and a viewer west of Mountain time would otherwise see that
// instant fall a day early.
function formatSwitchDate(ts) {
  if (!ts) return 'unknown';
  try {
    return new Date(ts * 1000).toLocaleDateString(undefined, {
      year: 'numeric', month: 'long', day: 'numeric', timeZone: 'America/Boise',
    });
  } catch (e) {
    return 'unknown';
  }
}

// "2026-08" -> "August 2026", for a month_award row's own month key
// (app/results.py's month_key()).
function formatMonth(monthKey) {
  if (!monthKey) return 'unknown';
  try {
    const [year, month] = monthKey.split('-').map(Number);
    return new Date(Date.UTC(year, month - 1, 1)).toLocaleDateString(undefined, {
      year: 'numeric', month: 'long', timeZone: 'UTC',
    });
  } catch (e) {
    return monthKey;
  }
}

function copyToClipboard(text, button) {
  const original = button.textContent;
  const revert = () => { button.textContent = original; };
  navigator.clipboard.writeText(text).then(() => {
    button.textContent = 'Copied';
    setTimeout(revert, 1500);
  }).catch(() => {
    button.textContent = 'Copy failed';
    setTimeout(revert, 1500);
  });
}

function buildCopyRow(value) {
  const row = document.createElement('div');
  row.className = 'account-copy-row';

  const input = document.createElement('input');
  input.type = 'text';
  input.readOnly = true;
  input.value = value;

  const btn = document.createElement('button');
  btn.type = 'button';
  btn.textContent = 'Copy';
  btn.addEventListener('click', () => copyToClipboard(value, btn));

  row.appendChild(input);
  row.appendChild(btn);
  return row;
}

// Canonical wording for MeshCore's six join-time setup steps -- copied
// VERBATIM (do not reword or summarize) from frontend/docs.html's
// #setup-meshcore <ol>, the one place this copy is meant to live. This
// app has no template engine (static HTML + str.replace is the
// convention, per this file's own module docstring), so this array is
// the closest thing to a single source: it cannot include docs.html's
// markup directly, so keep it in sync BY HAND whenever either changes.
const MESHCORE_SETUP_STEPS = [
  'Open MeshMapper, then Settings, then scroll to API Endpoints.',
  'Toggle Custom API Endpoint on.',
  'Paste <code>https://meshwars.com/api/mc/ingest</code> as the URL. Do not paste the <code>meshmapper://</code> link here -- that one is only for Import from Clipboard, not a web address.',
  'Paste your API key into the API Key field, then save.',
  '<strong>In the same API section, make sure Include Contact Key is on.</strong> This is the single most common reason a MeshCore player sees nothing happen: without it, MeshWars never learns which radio the batch came from, so nothing can be credited to you.',
  'Start a wardriving session. Nothing is sent to MeshWars between sessions.',
];

// Renders MESHCORE_SETUP_STEPS as the same <ol class="rules-list">
// docs.html and join.html both use (rules.css is already loaded on this
// page). Each <li>'s content is one of the fixed, developer-authored
// strings above -- never anything server- or user-supplied -- so
// innerHTML here carries none of the risk this file's module docstring
// warns dynamic values away from.
function buildMeshcoreSetupSteps() {
  const ol = document.createElement('ol');
  ol.className = 'rules-list';
  MESHCORE_SETUP_STEPS.forEach((stepHtml) => {
    const li = document.createElement('li');
    li.innerHTML = stepHtml;
    ol.appendChild(li);
  });
  return ol;
}

function teamLine(team) {
  const span = document.createElement('span');
  span.textContent = team;
  span.style.color = TEAM_COLORS[team] || 'inherit';
  span.style.fontWeight = '700';
  return span;
}

// ---- Sign in (GET /auth/providers) -- signed-out state --------------------

async function renderSignedOut() {
  document.getElementById('account-signed-out').hidden = false;
  const wrap = document.getElementById('account-signin-providers');
  const noneEl = document.getElementById('account-signin-none');
  const emailForm = document.getElementById('account-signin-email-form');
  const magicLinkBtn = document.getElementById('account-signin-magic-link-btn');

  const providers = await fetchProviders();

  // "email" is rendered as its own address-field-and-submit form
  // (#account-signin-email-form below), not a plain provider link --
  // see frontend/signin-email.js's own header comment for why (there
  // is no GET /auth/email/start redirect to point one at). Same
  // component frontend/link.js's #link-email-form uses.
  const hasEmail = providers.some((p) => p.name === 'email');
  const linkableProviders = providers.filter((p) => p.name !== 'email');

  if (providers.length === 0 && !PASSWORD_SIGNIN_AVAILABLE) {
    // Truly nothing configured anywhere -- see this deployment's own
    // GET /auth/providers. Left as `providers`, not `linkableProviders`,
    // so an email-only deployment (nothing here to render, but email
    // sign-in IS reachable from /join or /link) never shows this
    // page's "no sign-in method enabled" hint when one genuinely is.
    // PASSWORD_SIGNIN_AVAILABLE is a constant `true` (see
    // frontend/signin-email.js's own header comment for why), so this
    // branch can no longer actually run -- left correct rather than
    // deleted, in case that ever stops being true.
    noneEl.hidden = false;
    if (emailForm) emailForm.hidden = true;
    return;
  }
  noneEl.hidden = true;
  renderProviderButtons(linkableProviders, wrap);

  // The email <form> now always has something to offer -- password
  // sign-in (#account-signin-password-group), which is never gated by
  // GET /auth/providers -- so unlike before, it is no longer hidden
  // when magic-link email itself isn't configured. Only the magic-link
  // button is gated on `hasEmail`, same as it always was.
  if (emailForm) emailForm.hidden = false;
  if (magicLinkBtn) magicLinkBtn.hidden = !hasEmail;
}

// ---- Sign-in methods (GET /api/account's own identities array) -----------

function showIdentitiesError(message) {
  const el = document.getElementById('account-identities-error');
  el.textContent = message;
  el.hidden = false;
}

async function handleUnlinkIdentity(provider, button) {
  button.disabled = true;
  try {
    const res = await fetch(`/api/account/identity/${encodeURIComponent(provider)}`, { method: 'DELETE' });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      const message = (data && typeof data.error === 'string')
        ? data.error
        : 'Something went wrong. Try again in a moment.';
      showIdentitiesError(message);
      button.disabled = false;
      return;
    }
    await refreshAccountCore();
  } catch (err) {
    showIdentitiesError('Could not reach the server. Check your connection and try again.');
    button.disabled = false;
  }
}

function renderIdentities(identities) {
  document.getElementById('account-identities-error').hidden = true;
  const list = document.getElementById('account-identities');
  list.replaceChildren();
  if (!identities || identities.length === 0) {
    const li = document.createElement('li');
    li.className = 'account-identities-empty';
    li.textContent = 'No sign-in methods connected.';
    list.appendChild(li);
    return;
  }
  identities.forEach((identity) => {
    const li = document.createElement('li');
    li.className = 'account-identity-item';

    const nameLine = document.createElement('div');
    nameLine.className = 'account-identity-name';
    const strong = document.createElement('strong');
    strong.textContent = identity.label || identity.provider;
    nameLine.appendChild(strong);
    li.appendChild(nameLine);

    if (identity.email) {
      const emailLine = document.createElement('div');
      emailLine.className = 'account-identity-detail';
      emailLine.textContent = identity.email;
      li.appendChild(emailLine);
    }

    const detailLine = document.createElement('div');
    detailLine.className = 'account-identity-detail';
    detailLine.textContent =
      `Added ${formatDate(identity.linked_at)} — last used ${formatDateTime(identity.last_login_at)}`;
    li.appendChild(detailLine);

    // can_remove already reflects the server's own last-door count
    // (see app/account_api.py's _door_counts()) -- a button is only
    // ever rendered when the backend would actually accept the
    // request, per this page's own hard rule never to offer one the
    // server would refuse.
    if (identity.can_remove) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'account-identity-disconnect-btn';
      btn.textContent = 'Disconnect';
      btn.addEventListener('click', () => handleUnlinkIdentity(identity.provider, btn));
      li.appendChild(btn);
    } else {
      const note = document.createElement('div');
      note.className = 'account-identity-detail account-identity-lastdoor';
      note.textContent = 'This is your only way to sign in — connect another method or set a password first.';
      li.appendChild(note);
    }

    list.appendChild(li);
  });
}

// ---- Sign-in methods: connect another provider (signed-in state) ---------

// The list just above (renderIdentities()) shows what's already
// connected; this fills #account-identities-add-providers with what
// ISN'T -- reusing renderSignedOut()'s exact same component
// (fetchProviders() + renderProviderButtons(), both imported from
// signin-email.js) rather than a second copy of it. The only two
// things specific to this, signed-in, context: "email" is filtered out
// here too (there is still no /auth/email/start redirect to point a
// plain link at, and this page has no other way to add a second EMAIL
// identity while signed in either -- adding one is out of scope for
// this control, which only ever offers what GET /auth/providers lists),
// and a provider this account already holds an identity for is filtered
// out as well, using the SAME `identities` array renderIdentities() was
// just called with, so the two lists can never show the same provider
// twice between them.
//
// Clicking a button here hits the exact same `/auth/{provider}/start`
// -> `/auth/{provider}/callback` round trip the signed-out panel's
// buttons do -- no separate endpoint. What's different is only which
// case app/oauth_api.py's resolve_oauth_callback() takes once that
// callback lands: case 2 (a session already exists) links the new
// identity onto THIS account and keeps the current session, rather
// than case 1/3's fresh login. See recordProviderLinkAttempt() below
// for why this also writes one line to sessionStorage before letting
// that navigation proceed.
async function renderAddIdentityProviders(identities) {
  const wrap = document.getElementById('account-identities-add-providers');
  const hint = document.getElementById('account-identities-add-hint');
  if (!wrap) return;

  const linkedProviders = new Set((identities || []).map((i) => i.provider));
  const providers = await fetchProviders();
  const addable = providers.filter((p) => p.name !== 'email' && !linkedProviders.has(p.name));

  renderProviderButtons(addable, wrap, 'Connect');
  if (hint) hint.hidden = addable.length !== 0;
}

// sessionStorage key recordProviderLinkAttempt()/
// checkProviderLinkOutcome() below share -- see the pair's own
// comments for the full round trip this exists to detect.
const _PROVIDER_LINK_ATTEMPT_KEY = 'mw_account_provider_link_attempt';

// How stale a recorded attempt can be and still be trusted as "this is
// the flow that just finished" rather than some earlier, abandoned one
// (a tab left open for hours, then finally closed and reopened to a
// bookmarked /account) -- generous next to how long an actual OAuth
// round trip takes, narrow enough that a genuinely old attempt is just
// ignored rather than misreported.
const _PROVIDER_LINK_ATTEMPT_MAX_AGE_MS = 15 * 60 * 1000;

// Called once, at page load, on #account-identities-add-providers --
// event delegation on the wrap rather than a listener per button, so
// re-rendering that wrap's contents (renderAddIdentityProviders() runs
// again after every Security-panel mutation) never has to re-wire
// anything. Records which account this browser was signed in as right
// before following one of these links out to a provider's consent
// screen, in sessionStorage rather than a variable, because the
// consent screen and the callback that follows it are both full
// navigations away from and back to this page -- nothing kept only in
// memory survives that round trip, and sessionStorage is scoped to
// this tab and this origin, so it survives the trip through the
// provider's own domain and back untouched (see MDN's own note on
// Storage lifetime: a tab's storage area for an origin persists for as
// long as the tab does, regardless of what other origins it visits in
// between).
//
// What this is FOR: app/oauth_api.py's case 1 is checked BEFORE case
// 2, unconditionally (see that module's own comment on
// resolve_oauth_callback) -- an identity that already belongs to a
// DIFFERENT account always logs in to THAT account instead of linking
// onto whoever was already signed in, silently replacing the session
// cookie. That outcome is a plain, successful redirect to /account
// with no `auth_error` at all (only a failed attempt gets one -- see
// _callback_error_response's own docstring), so it is otherwise
// indistinguishable, from this page alone, from the intended case-2
// outcome (linked onto the SAME account). Comparing the account id
// recorded here against GET /api/account's own account_id once this
// page reloads (checkProviderLinkOutcome() below) is the only signal
// this page has for telling the two apart.
function recordProviderLinkAttempt() {
  try {
    sessionStorage.setItem(
      _PROVIDER_LINK_ATTEMPT_KEY,
      JSON.stringify({ accountId: lastAccountData ? lastAccountData.account_id : null, ts: Date.now() }),
    );
  } catch (err) {
    // Private browsing / storage disabled -- the account-switch check
    // below just finds nothing and stays silent, same as a reader who
    // never clicked one of these buttons at all.
  }
}

function setupAddIdentityProviderTracking() {
  const wrap = document.getElementById('account-identities-add-providers');
  if (!wrap) return;
  wrap.addEventListener('click', (e) => {
    if (e.target.closest('a.signin-provider-btn')) recordProviderLinkAttempt();
  });
}

// The other half of recordProviderLinkAttempt() above -- read once,
// per page load, after GET /api/account's own account_id for THIS load
// is known. Consumes (clears) the recorded attempt either way, so a
// single click here only ever gets checked once, not on every
// unrelated future page load.
function checkProviderLinkOutcome(currentAccountId) {
  let raw = null;
  try { raw = sessionStorage.getItem(_PROVIDER_LINK_ATTEMPT_KEY); } catch (err) { raw = null; }
  if (!raw) return;
  try { sessionStorage.removeItem(_PROVIDER_LINK_ATTEMPT_KEY); } catch (err) { /* ignore */ }

  let info = null;
  try { info = JSON.parse(raw); } catch (err) { info = null; }
  if (!info || info.accountId == null) return;
  if (Date.now() - info.ts > _PROVIDER_LINK_ATTEMPT_MAX_AGE_MS) return;

  if (info.accountId !== currentAccountId) {
    showIdentitiesError(
      'That sign-in method already belongs to a different account — you are now signed in as that account instead of the one you started from.',
    );
  }
}

// ---- Player (GET /api/account's own player field, or null) ---------------

// Split from the visibility toggle below (updatePlayerLinkedCopy vs
// renderPlayer) so the wizard can refresh the linked-state copy the
// instant a player exists without also flipping #account-player-linked
// into view before the wizard is actually done showing it (the
// one-time key reveal, and the conditional password step) -- see
// finishWizard()'s own comment. Every OTHER caller here (loadAccount(),
// handleTeamSwitchConfirm()) wants both together, which is exactly
// what renderPlayer() below still does.
function updatePlayerLinkedCopy(player) {
  document.getElementById('account-player-name').replaceChildren(
    document.createTextNode('Name: '),
    (() => {
      const strong = document.createElement('strong');
      strong.textContent = player.display_name;
      strong.style.color = TEAM_COLORS[player.team] || 'inherit';
      return strong;
    })(),
  );
  document.getElementById('account-player-team').textContent = `Team: ${player.team}`;
}

// ---- Security: API key panel wording (has-a-key vs never-had-one) --------
//
// #account-key-panel used to hardcode rotate-flavored copy -- "Rotate
// key", "breaks anything still using the old one" -- for every player,
// which is false for one who has never been shown a key at all. A
// signed-in Meshtastic join is the main case that now actually stays
// key-less: app/join_api.py's join() skips minting one entirely for
// that combination (see its own comment at the "Create the player,
// and the key" step), so has_api_key is genuinely false there, not
// just hidden client-side. The same wording also covers whatever else
// leaves a player with no live key, e.g. an operator revoking one with
// nothing reissued. GET
// /api/account's player.has_api_key (app/account_api.py's
// _has_unrevoked_key()) is the single source of truth for which
// wording applies. Called from renderPlayer() below so it stays in
// sync with every path that already keeps the rest of the Player
// panel current, and again after a successful generate/rotate (see
// handleRotateKeyConfirm() below) since that call can flip a
// never-had-one player straight into having-one.
function renderKeyPanel(hasApiKey) {
  const hintEl = document.getElementById('account-key-panel-hint');
  const btnEl = document.getElementById('account-rotate-key-btn');
  const confirmStrong = document.getElementById('account-rotate-key-confirm-strong');
  const confirmDetail = document.getElementById('account-rotate-key-confirm-detail');
  const confirmBtn = document.getElementById('account-rotate-key-confirm-btn');
  if (hasApiKey) {
    hintEl.textContent =
      "Rotating your key immediately breaks anything still using the old one — including MeshMapper. "
      + "You will need to paste the new key into MeshMapper's Settings, then API Endpoints, before wardriving works again.";
    btnEl.textContent = 'Rotate key';
    confirmStrong.textContent = 'This revokes your current key the instant it finishes.';
    confirmDetail.textContent =
      'Anything still using it — most likely MeshMapper — stops working immediately, until you paste in the new one below. This cannot be undone.';
    confirmBtn.textContent = 'Yes, rotate my key';
  } else {
    hintEl.textContent =
      "Generate an API key for your player. MeshCore players paste this into MeshMapper; Meshtastic doesn't need one unless you want it for something else.";
    btnEl.textContent = 'Generate key';
    confirmStrong.textContent = 'This creates your first API key.';
    confirmDetail.textContent = "You'll only see it once, so copy it and save it somewhere safe.";
    confirmBtn.textContent = 'Yes, generate my key';
  }
}

function renderPlayer(player) {
  const linkedEl = document.getElementById('account-player-linked');
  const unlinkedEl = document.getElementById('account-player-unlinked');
  renderKeyPanel(!!(player && player.has_api_key));
  if (player) {
    updatePlayerLinkedCopy(player);
    linkedEl.hidden = false;
    unlinkedEl.hidden = true;
  } else {
    linkedEl.hidden = true;
    unlinkedEl.hidden = false;
  }
}

// ---- Sign-up wizard (#account-wizard) -------------------------------------
//
// One step visible at a time -- see account.html's own comment on
// #account-wizard for the full design rationale. Two paths share the
// same fork (#account-wizard-step-fork): Path A adopts an existing
// player by key (#account-connect-form, POST /api/account/link-key,
// unchanged from before this screen split) in one step; Path B
// registers a new player (#account-join-form, POST /api/join, also
// unchanged) across three steps -- name, team, then radio type + Join.
// Both paths, on success, hand off to finishWizard() below, which
// decides whether a password step is still owed before the wizard can
// actually close.
//
// The whole "register for the first time" flow was moved here from
// frontend/join.js originally -- see this file's own module docstring
// for why. Collects only display name + team + protocol: no
// invite-code field (a signed-in caller is never asked for one -- see
// app/join_api.py's join() docstring for the server-side gate this
// relies on), and no radio picker either -- #account-add-radio-form
// further down (Radios & troubleshooting, revealed the instant either
// path succeeds by applyPlayerGate()) already exists for adding a
// radio to a linked player, so a second, join-specific copy of that
// picker would be the exact kind of duplicated join logic this was
// told not to introduce.
let selectedJoinTeam = null;
let wizardPasswordActive = false;

const WIZARD_STEP_IDS = {
  fork: 'account-wizard-step-fork',
  key: 'account-wizard-step-key',
  'key-done': 'account-wizard-step-key-done',
  name: 'account-wizard-step-name',
  team: 'account-wizard-step-team',
  join: 'account-wizard-step-join',
  // Keeps its original id -- account.html's own comment on
  // #account-join-result explains why (the one-time key display,
  // untouched from before this screen split).
  done: 'account-join-result',
  password: 'account-wizard-step-password',
};
const WIZARD_HEADING_IDS = {
  fork: 'account-wizard-heading-fork',
  key: 'account-wizard-heading-key',
  'key-done': 'account-wizard-heading-key-done',
  name: 'account-wizard-heading-name',
  team: 'account-wizard-heading-team',
  join: 'account-wizard-heading-join',
  done: 'account-wizard-heading-done',
  password: 'account-wizard-heading-password',
};

// The two "it worked" steps (done/key-done) are a contradiction next to
// #account-wizard-intro-hint's "No player is connected to this account
// yet." right above the whole wizard -- see account.html's own comment
// on that paragraph. Every other step still wants it: an account with
// no player really doesn't have one yet.
const WIZARD_STEPS_WITH_PLAYER = new Set(['key-done', 'done', 'password']);

// Shows exactly one wizard step and hides the rest, then moves focus to
// that step's own heading (an <h3> for every step except Team, whose
// heading is a <legend> -- both are tabindex="-1" in account.html
// specifically so this can focus them; neither is in the normal tab
// order otherwise). Satisfies the "move focus to the new step's
// heading or first field" rule for ordinary forward/back navigation --
// the separate "move focus to the offending field" rule for a failed
// validation is handled by the individual handleWizard*Continue()
// functions below instead, since only they know which field failed.
// Every link inside the dialog opens in a new tab. Matt hit this: a link
// followed in the same tab tears the whole dialog down with the page,
// and on the key step that destroys a one-time API key that cannot be
// recovered -- the same loss the "I've saved my key" gate exists to
// prevent, arriving by a route that gate never watched. Applied by
// walking the dialog rather than by hardcoding target="_blank" in the
// markup, so a link added to any step later inherits this instead of
// quietly reintroducing the hazard. rel goes on with it: target=_blank
// without noopener hands the new page a live handle on this one.
function forceWizardLinksToNewTab() {
  const dialog = document.getElementById('account-wizard-dialog');
  if (!dialog) return;
  dialog.querySelectorAll('a[href]').forEach((a) => {
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
  });
}

// The browser's own "leave site?" prompt, armed ONLY while an unsaved
// one-time key is on screen. Deliberately not armed for the rest of the
// wizard: every other step can be started over at no cost, so prompting
// there would be nagging. This step cannot -- the key is shown once and
// only a hash of it is stored, so a navigation away from here is
// unrecoverable, which is exactly the case beforeunload is for.
//
// Checks account-join-key-slot's own content rather than just this
// step's visibility, because the step is also used for a Meshtastic
// join, which shows no key at all (see handleJoinSubmit() above) --
// nothing unrecoverable is on screen there, so this must not arm for
// it.
function wizardKeyIsUnsaved() {
  const step = document.getElementById(WIZARD_STEP_IDS.done);
  if (!step || step.hidden) return false;
  const keySlot = document.getElementById('account-join-key-slot');
  return !!(keySlot && keySlot.childElementCount > 0);
}

function guardWizardKeyUnload(e) {
  if (!wizardKeyIsUnsaved()) return undefined;
  e.preventDefault();
  // Browsers ignore custom text here and show their own wording; the
  // assignment is still required for the prompt to appear at all.
  e.returnValue = '';
  return '';
}

function showWizardStep(step) {
  Object.values(WIZARD_STEP_IDS).forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.hidden = true;
  });
  const target = document.getElementById(WIZARD_STEP_IDS[step]);
  if (target) target.hidden = false;
  const introHint = document.getElementById('account-wizard-intro-hint');
  if (introHint) introHint.hidden = WIZARD_STEPS_WITH_PLAYER.has(step);
  forceWizardLinksToNewTab();
  const heading = document.getElementById(WIZARD_HEADING_IDS[step]);
  if (heading) heading.focus();
}

// Same swatch markup/behavior as buildTeamSwitchPicker() further down
// (account-team-switch's own picker), simplified: no "current team"
// disabled state (there is no current team yet) and no confirmation
// step (switching teams gives up held ground and is rate-limited;
// picking a team to join for the first time is neither). Not factored
// into one shared builder with buildTeamSwitchPicker() -- the two
// diverge enough (disabled state, confirm step, target picker id) that
// sharing one function would need as many branches as just having two
// short ones. The picker itself sits inside a <fieldset>/<legend> in
// account.html (#account-wizard-step-team) so the group has a real
// accessible name -- these swatches don't need role="radio" of their
// own on top of that.
function buildJoinTeamPicker() {
  const wrap = document.getElementById('account-join-team-picker');
  if (!wrap) return;
  wrap.replaceChildren();
  selectedJoinTeam = null;
  TEAM_ORDER.forEach((team) => {
    const swatch = document.createElement('button');
    swatch.type = 'button';
    swatch.className = 'account-team-swatch';
    swatch.style.setProperty('--swatch-color', TEAM_COLORS[team]);
    swatch.textContent = team;
    swatch.addEventListener('click', () => {
      wrap.querySelectorAll('.account-team-swatch').forEach((b) => b.classList.remove('active'));
      swatch.classList.add('active');
      selectedJoinTeam = team;
    });
    wrap.appendChild(swatch);
  });
}

function showJoinError(message) {
  const el = document.getElementById('account-join-error');
  el.textContent = message;
  el.hidden = false;
}

function clearJoinError() {
  const el = document.getElementById('account-join-error');
  el.textContent = '';
  el.hidden = true;
}

function showConnectError(message) {
  const el = document.getElementById('account-connect-error');
  el.textContent = message;
  el.hidden = false;
}

function clearConnectError() {
  const el = document.getElementById('account-connect-error');
  el.textContent = '';
  el.hidden = true;
}

// ---- Wizard navigation (fork + back/continue on every step) --------------

function handleWizardForkKey() {
  clearConnectError();
  showWizardStep('key');
}
function handleWizardForkNew() {
  clearJoinError();
  showWizardStep('name');
}
function handleWizardKeyBack() {
  clearConnectError();
  showWizardStep('fork');
}
function handleWizardNameBack() {
  clearJoinError();
  showWizardStep('fork');
}
function handleWizardNameContinue() {
  clearJoinError();
  const nameInput = document.getElementById('f-account-join-name');
  if (!nameInput.value.trim()) {
    showJoinError('Enter a display name.');
    nameInput.focus();
    return;
  }
  showWizardStep('team');
}
function handleWizardTeamBack() {
  clearJoinError();
  showWizardStep('name');
}
function handleWizardTeamContinue() {
  clearJoinError();
  if (!selectedJoinTeam) {
    showJoinError('Choose a team.');
    const firstSwatch = document.querySelector('#account-join-team-picker .account-team-swatch');
    if (firstSwatch) firstSwatch.focus();
    return;
  }
  showWizardStep('join');
}
function handleWizardJoinBack() {
  clearJoinError();
  showWizardStep('team');
}
function handleWizardDoneContinue() {
  finishWizard();
}
function handleWizardKeyDoneContinue() {
  finishWizard();
}

// ---- Wizard completion: the conditional password step --------------------
//
// Called once either path succeeds (end of handleJoinSubmit()/
// handleConnectSubmit() below). Reads the SAME owes_password signal
// #account-owes-password-banner already reads (GET /api/account,
// app/account_api.py's _owes_password()) -- not re-derived here, just
// read off the freshly-fetched lastAccountData each caller sets first.
// If it's owed, the wizard's last step IS the password form (relocated
// here by renderOwesPasswordBanner() below, in place of its usual
// banner slot, for exactly as long as wizardPasswordActive is true);
// handlePasswordSubmit()'s own success path calls completeWizard() once
// that's done. If it's not owed, there's nothing left to do, so this
// closes the wizard immediately.
function finishWizard() {
  if (lastAccountData && lastAccountData.owes_password) {
    wizardPasswordActive = true;
    renderOwesPasswordBanner(lastAccountData);
    showWizardStep('password');
    return;
  }
  completeWizard();
}

// Closes the wizard by closing #account-wizard-dialog -- everything
// completing the wizard actually needs to do (suppressing
// wizardPasswordActive, putting #account-password-form back in its
// normal home, flipping the Player panel over to its "linked" summary)
// now lives in handleWizardDialogClosed() below, wired to the dialog's
// own native "close" event, so it runs identically whether the dialog
// closed because the wizard finished or because the reader dismissed it
// early (Escape, or the close button) -- see that function's own
// comment.
function completeWizard() {
  closeWizardDialog();
}

// ---- Wizard dialog (#account-wizard-dialog, native <dialog>) -------------
//
// showModal()/close() give this focus trapping, Escape handling, a
// ::backdrop (styled in account.css) and background inerting for free --
// nothing here hand-rolls any of that. wizardDialogOpener remembers
// whichever element opened it (the boot-time auto-open passes null; the
// "Set up your player" button passes itself), purely so
// handleWizardDialogClosed() below has something to return focus to.
let wizardDialogOpener = null;

function openWizardDialog(opener) {
  const dialog = document.getElementById('account-wizard-dialog');
  if (!dialog || dialog.open) return;
  wizardDialogOpener = opener || null;
  dialog.showModal();
  // Armed for the dialog's whole life; guardWizardKeyUnload() decides
  // per-navigation whether it actually has anything to protect.
  window.addEventListener('beforeunload', guardWizardKeyUnload);
  // Always starts back at the fork -- this can be a fresh open (the
  // boot-time auto-open, or the route-back button after an earlier
  // dismiss) as easily as a reopen mid-flow, and there's no signal
  // worth keeping progress against either way. showWizardStep() also
  // moves focus to the step's own heading, satisfying "move focus into
  // the dialog when it opens" -- has to run AFTER showModal(), not
  // before: an element inside a still-closed <dialog> isn't focusable.
  showWizardStep('fork');
  // A dialog opening while a password is independently owed (unrelated
  // to this wizard -- see isWizardDialogOpen() above) needs the banner
  // suppressed the instant it opens, not just on the next unrelated
  // re-render.
  if (lastAccountData) renderOwesPasswordBanner(lastAccountData);
}

function closeWizardDialog() {
  const dialog = document.getElementById('account-wizard-dialog');
  if (dialog && dialog.open) dialog.close();
}

function handleWizardOpenBtnClick(e) {
  openWizardDialog(e.currentTarget);
}

function handleWizardDialogCloseBtnClick() {
  closeWizardDialog();
}

// Fires on the dialog's own native "close" event -- covers every way it
// can close: the explicit close button, Escape (the platform fires
// "cancel" then "close"), and this file's own closeWizardDialog() once
// the wizard actually finishes. One handler for all three so dismissing
// early is never a second, worse-tested code path than finishing
// normally.
//
// Unconditionally re-syncs from lastAccountData rather than trusting
// which step was showing: a dismiss after Join/Connect succeeded but
// before "Continue", or during the conditional password step, still
// needs the Player panel and the owes-password banner to reflect
// whatever the server actually holds by now -- exactly what
// renderPlayer()/renderOwesPasswordBanner() already do everywhere else
// on this page. If the dismiss landed mid password-step,
// wizardPasswordActive is still true here; clearing it before calling
// renderOwesPasswordBanner() is what lets the top banner (Security's
// actual, ordinary job) take back over instead of staying suppressed --
// see that function's own comment on why it's suppressed at all.
function handleWizardDialogClosed() {
  window.removeEventListener('beforeunload', guardWizardKeyUnload);
  wizardPasswordActive = false;
  if (lastAccountData) {
    renderOwesPasswordBanner(lastAccountData);
    renderPlayer(lastAccountData.player);
  }
  // Falls back to the route-back button itself when there was no real
  // opener to return to -- the boot-time auto-open passes null (nothing
  // was focused first; the browser's own default focus restoration has
  // nowhere useful to send it), so without this a keyboard user who
  // just hit Escape on the very first page load would land back on
  // nothing at all. #account-wizard-open-btn is only ever on screen and
  // focusable when there's still no player to link (a player now linked
  // hides it along with the rest of #account-player-unlinked) --
  // checked rather than assumed either way.
  const opener = wizardDialogOpener || document.getElementById('account-wizard-open-btn');
  wizardDialogOpener = null;
  if (opener && document.body.contains(opener) && !opener.closest('[hidden]')) {
    opener.focus();
  }
}

// ---- Join (POST /api/join, session-authenticated) ------------------------

// The wizard's closing step used to give the same hint no matter which
// radio type was picked on the Join step ("Setting up MeshMapper or the
// Meshtastic app..."). MeshMapper is the MeshCore wardriving app
// (frontend/docs.html) -- Meshtastic does not use it at all, so a
// Meshtastic player was being pointed at an app that plays no part in
// their setup. Branches on the protocol selected on the Join step
// instead; called from the join success handler below, before
// showWizardStep('done') runs so its forceWizardLinksToNewTab() call
// also covers whichever link this just inserted.
function buildJoinClosingHint(protocol) {
  const hint = document.getElementById('account-join-closing-hint');
  if (!hint) return;
  hint.replaceChildren();

  if (protocol !== 'mt') {
    // MeshCore: unchanged from before this function existed -- the key
    // really does go into MeshMapper, so this copy is already correct.
    hint.appendChild(document.createTextNode('Setting up MeshMapper for the first time? The '));
    const docsLink = document.createElement('a');
    docsLink.href = '/docs';
    docsLink.textContent = 'Docs page';
    hint.appendChild(docsLink);
    hint.appendChild(document.createTextNode(' walks through it.'));
    return;
  }

  // Meshtastic: there is no key on this path at all -- app/join_api.py
  // does not mint one for a signed-in Meshtastic join, because nothing
  // on this side consumes it (FreqMapper's ingest uses its own upstream
  // credential, and check-ins match on registered node id) and the
  // player is already bound to the account, so there is no later claim
  // to authenticate either. An earlier draft of this line told the
  // reader to save a key -- written when the key was merely hidden
  // rather than skipped, and false the moment it actually was. What is
  // left is where to go next: FreqMapper as the recommendation, then
  // position packets as the fallback with the 2.8 caveat.
  hint.appendChild(document.createTextNode(
    'Meshtastic does not need an API key — nothing on your radio or in any app uses one. '
    + 'You can generate one from Security below if you ever want it for something else. '
    + 'Use FreqMapper: see the ',
  ));
  const setupLink = document.createElement('a');
  setupLink.href = 'https://help.freqmapper.net/';
  setupLink.textContent = 'setup guide';
  hint.appendChild(setupLink);
  hint.appendChild(document.createTextNode(' on the FreqMapper site, and install it at '));
  const installLink = document.createElement('a');
  installLink.href = 'https://dev.freqmapper.net';
  installLink.textContent = 'dev.freqmapper.net';
  hint.appendChild(installLink);
  hint.appendChild(document.createTextNode(
    ' — iOS via TestFlight, Android via APK. If you’d rather not, position data works too, but as of '
    + 'Meshtastic 2.8, precise position isn’t sent over the freq51 channel. We recommend FreqMapper for '
    + 'Meshtastic tile painting.',
  ));
}

async function handleJoinSubmit(e) {
  e.preventDefault();
  clearJoinError();

  const nameInput = document.getElementById('f-account-join-name');
  const displayName = nameInput.value.trim();
  if (!displayName) {
    showJoinError('Enter a display name.');
    showWizardStep('name');
    nameInput.focus();
    return;
  }
  if (!selectedJoinTeam) {
    showJoinError('Choose a team.');
    showWizardStep('team');
    const firstSwatch = document.querySelector('#account-join-team-picker .account-team-swatch');
    if (firstSwatch) firstSwatch.focus();
    return;
  }
  const protocol = document.getElementById('f-account-join-protocol').value;

  const submitBtn = document.getElementById('account-join-submit');
  submitBtn.disabled = true;
  try {
    // No invite_code in this body at all -- and no credentials option
    // needed either, since a same-origin fetch already sends this
    // page's own session cookie by default. That cookie is what
    // app/join_api.py's join() actually checks (Depends(optional_session))
    // to skip the invite-code requirement -- there is no client-side
    // flag here that could be tampered with to fake that; the gate is
    // entirely server-side.
    const res = await fetch('/api/join', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ display_name: displayName, team: selectedJoinTeam, protocol }),
    });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      const message = (data && typeof data.error === 'string')
        ? data.error
        : `Join failed (status ${res.status}).`;
      showJoinError(message);
      submitBtn.disabled = false;
      // "that name is taken" (app/join_api.py's join(), 409 -- checked
      // at submit time, i.e. from the Join step, not the Name step
      // where the name was actually entered) is the one server-side
      // rejection a visitor can actually act on -- send them back to
      // fix the field it's actually about, same as a client-side
      // validation failure on this same field does just above.
      if (data && data.error === 'that name is taken') {
        showWizardStep('name');
        nameInput.focus();
      }
      return;
    }

    // Success. Registration is one-time -- disable every control in
    // this form rather than resetting it for a second submit, same
    // reasoning frontend/join.js's own handleJoinClick() gives for
    // leaving its own Join button disabled after success.
    nameInput.disabled = true;
    document.getElementById('f-account-join-protocol').disabled = true;
    document.getElementById('account-join-team-picker')
      .querySelectorAll('.account-team-swatch')
      .forEach((b) => { b.disabled = true; });

    // Meshtastic doesn't get a key shown here at all -- and, for this
    // signed-in path, none is minted server-side either (app/join_api.py's
    // join(), the "Create the player, and the key" step): no app on
    // that side ever stores one, so handing over a one-time secret
    // here just to have nowhere to put it was confusing, not useful,
    // and a linked player has nothing left for a key to claim. data.key
    // is simply absent from the response now (not "" or null) -- see
    // _registration_response() in app/join_api.py. POST
    // /api/account/rotate-key works fine from this no-key starting
    // point if the player wants one later, see account-key-panel below.
    // wizardKeyIsUnsaved() keys off account-join-key-slot actually
    // having content, not off this step merely being visible, so
    // leaving that slot empty here is also what keeps the beforeunload
    // guard from arming for a step with nothing unrecoverable on it.
    const doneContinueBtn = document.getElementById('account-wizard-done-continue-btn');
    if (protocol === 'mt') {
      document.getElementById('account-join-success').textContent =
        `You're registered for team ${data.team}.`;
      document.getElementById('account-join-key-slot').replaceChildren();
      document.getElementById('account-join-mc-setup-steps').replaceChildren();
      doneContinueBtn.textContent = 'Continue';
    } else {
      document.getElementById('account-join-success').textContent =
        `You're registered for team ${data.team}. Copy your API key below — this is the only time it will ever be shown.`;
      document.getElementById('account-join-key-slot').replaceChildren(buildCopyRow(data.key));
      document.getElementById('account-join-mc-setup-steps').replaceChildren(buildMeshcoreSetupSteps());
      doneContinueBtn.textContent = "I've saved my key";
    }
    buildJoinClosingHint(protocol);
    showWizardStep('done');

    // Re-fetch the canonical account object rather than building one
    // from /api/join's own response shape (display_name/team/protocol/
    // key -- built for the anonymous flow's key-display step, not a
    // player_id or owes_password) -- same "re-fetch after a mutation"
    // pattern loadAccount() already uses after maybeCompletePendingLink().
    // The new player is already linked to this account server-side, in
    // the SAME transaction that created it (see join()'s own
    // docstring) -- there is no separate link-key step to perform
    // here the way an anonymous join needs a follow-up bindPickedMcNode()/
    // bindPickedMtNode() call for a picked radio; there is no radio
    // picked here at all (see this section's own header comment).
    // renderPlayer() IS called here, and that is a change: it used to be
    // deliberately skipped, because the "You're in" key reveal lived
    // inside #account-player-unlinked and flipping that panel would have
    // torn the one-time key off the screen before anyone could copy it.
    // The key reveal now lives inside the wizard dialog, a sibling of
    // that panel rather than a child, so the flip can no longer touch
    // it. Skipping it is what left the page behind the dialog saying
    // "No player is connected to this account yet." with a "Set up your
    // player" button, underneath a dialog reading "You're in" -- two
    // contradictory claims visible through the backdrop at once, and
    // the wrong one waiting if the dialog were dismissed there.
    try {
      const accRes = await fetch('/api/account');
      if (accRes.ok) {
        const accData = await accRes.json();
        lastAccountData = accData;
        renderPlayer(accData.player);
      }
    } catch (err) {
      // The success line above already told them it worked; a failed
      // refresh here just means owes_password (and so which step the
      // "Continue" button below leads to) is decided from a slightly
      // stale lastAccountData instead of a fresh one.
    }
    applyPlayerGate(true);
    loadPlayerSections();
  } catch (err) {
    showJoinError('Could not reach the server. Check your connection and try again.');
    submitBtn.disabled = false;
  }
}

// ---- Connect by key (POST /api/account/link-key, session-authenticated) --

// Translates POST /api/account/link-key's own error codes
// (app/account_api.py's link_key()) into copy a visitor can actually
// act on, instead of showing the raw wire value verbatim. "unauthorized"
// deliberately covers BOTH a key that doesn't exist and one that was
// revoked -- see that route's own comment on why those two must stay
// indistinguishable from the response alone (anti-enumeration); this
// keeps that same one-message-for-both shape, it just phrases it for a
// person instead of echoing the status word.
function humanizeConnectError(data) {
  const code = data && typeof data.error === 'string' ? data.error : null;
  switch (code) {
    case 'api_key is required':
      return 'Enter your API key.';
    case 'unauthorized':
      return "That key doesn't match a player, or it's been revoked. Double-check it and try again.";
    case 'forbidden':
      return 'That key has been disabled.';
    case 'this account already has a linked player':
      return 'This account is already connected to a player.';
    case "that key's player is already linked to a different account":
      return "That key's player is already connected to a different account.";
    case 'rate limited':
      return 'Too many attempts. Wait a moment and try again.';
    default:
      return code || 'Something went wrong. Try again in a moment.';
  }
}

async function handleConnectSubmit(e) {
  e.preventDefault();
  clearConnectError();

  const input = document.getElementById('f-account-key');
  const rawKey = input.value.trim();
  if (!rawKey) {
    showConnectError('Enter your API key.');
    input.focus();
    return;
  }

  const submitBtn = document.getElementById('account-connect-submit');
  submitBtn.disabled = true;
  try {
    const res = await fetch('/api/account/link-key', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ api_key: rawKey }),
    });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      showConnectError(humanizeConnectError(data));
      input.focus();
      return;
    }
    input.value = '';
    if (data.player) updatePlayerLinkedCopy(data.player);
    applyPlayerGate(!!data.player);
    if (data.player) loadPlayerSections();

    // Confirms what just happened -- naming the adopted player -- on
    // its own step (#account-wizard-step-key-done) rather than letting
    // the form silently vanish into the linked-state summary with no
    // feedback at all.
    const successEl = document.getElementById('account-connect-success');
    successEl.textContent = data.player
      ? `Connected as ${data.player.display_name}, team ${data.player.team}.`
      : 'Connected.';
    showWizardStep('key-done');

    // Same reasoning as handleJoinSubmit() above: re-fetch so
    // finishWizard() reads a current owes_password rather than
    // whatever loadAccount() saw before this account had a player
    // (owes_password never actually depends on player state -- see
    // app/account_api.py's _owes_password() docstring -- but a fresh
    // read costs nothing and keeps this from silently relying on that
    // staying true).
    try {
      const accRes = await fetch('/api/account');
      if (accRes.ok) lastAccountData = await accRes.json();
    } catch (err) {
      // Fall through on whatever lastAccountData already held.
    }
  } catch (err) {
    showConnectError('Could not reach the server. Check your connection and try again.');
  } finally {
    submitBtn.disabled = false;
  }
}

// ---- Contents rail (built from the DOM, not hand-typed) ---------------
//
// docs.html/rules.html each hand-type their own <li> list because
// their section list never changes after load -- rules.js/docs.js just
// mark position in it. This page's section list DOES change (see PAGE
// STRUCTURE at the top of this file), so the rail markup in
// account.html starts as an empty <ul class="account-toc-list"> and
// this function is what fills it in: every <h2 id> under .account-body
// that isn't currently sitting under a `hidden` ancestor, in document
// order. Only h2's -- the rail is one entry per top-level area (Player,
// Radios & troubleshooting, Play, Security, Admin), the same
// granularity docs.html/rules.html's own rails use; a panel's own <h3>
// is reachable through search instead, same as an <h3> subsection is on
// those two pages. Admin is the one area that isn't always there at
// all -- #account-admin-group sits hidden under its own h2 for an
// account with no role, so this scan skips it exactly the way it
// already skips Radios & troubleshooting / Play for an account with
// no linked player (see #account-player-groups above).
function buildAccountToc() {
  const tocList = document.querySelector('.account-toc-list');
  if (!tocList) return;

  const headings = Array.from(document.querySelectorAll('.account-body h2[id]'))
    .filter((h) => !h.closest('[hidden]'));

  tocList.replaceChildren(...headings.map((h) => {
    const li = document.createElement('li');
    const a = document.createElement('a');
    a.href = '#' + h.id;
    a.textContent = (h.textContent || '').trim();
    li.appendChild(a);
    return li;
  }));
}

// ---- contents-rail scroll-spy (copied from rules.js/docs.js) ----------
//
// Same job, same IntersectionObserver approach as those two pages' own
// copies -- see rules.js's own header comment for why an observer
// rather than a scroll handler. The one difference: this page's own
// buildAccountToc() above can replace the rail's <a> elements at
// runtime (a group appearing once a player links, or Security's own
// content changing under refreshAccountCore()), so unlike the other
// two pages' one-time IIFE, this is a function this page calls again
// each time that could have happened -- disconnecting whatever
// observer it made last time first, so a stale one is never still
// watching sections that just got rebuilt out from under it.
let accountTocObserver = null;
function setupAccountScrollSpy() {
  if (accountTocObserver) {
    accountTocObserver.disconnect();
    accountTocObserver = null;
  }

  const links = Array.from(document.querySelectorAll('.rules-toc a[href^="#"]'));
  const sections = links
    .map((a) => document.getElementById(decodeURIComponent(a.hash.slice(1))))
    .filter(Boolean);

  if (!sections.length || !('IntersectionObserver' in window)) return;

  const byId = new Map(links.map((a) => [decodeURIComponent(a.hash.slice(1)), a]));
  const visible = new Set();

  function mark() {
    if (!visible.size) return;
    const top = sections.find((s) => visible.has(s.id));
    if (!top) return;
    for (const a of links) a.classList.remove('current');
    const a = byId.get(top.id);
    if (a) a.classList.add('current');
  }

  accountTocObserver = new IntersectionObserver((entries) => {
    for (const e of entries) {
      if (e.isIntersecting) visible.add(e.target.id);
      else visible.delete(e.target.id);
    }
    mark();
  }, {
    rootMargin: '-80px 0px -55% 0px',
    threshold: 0,
  });

  for (const s of sections) accountTocObserver.observe(s);
}

// Re-scans the DOM for the rail -- call this any time a whole heading
// could have appeared or disappeared (applyPlayerGate(), below) or the
// rail's own link set could otherwise be stale (loadPlayerSections()
// finishing, refreshAccountCore() re-rendering Security). Cheap enough
// (a few dozen DOM nodes at most) to call generously rather than
// trying to track precisely which call site actually needs it.
let handledInitialHash = false;
function refreshAccountNav() {
  buildAccountToc();
  setupAccountScrollSpy();

  // A direct #anchor load (e.g. a link to /account#security) needs
  // handling by hand: the browser's own native on-load anchor scroll
  // needs the target to already be visible the instant the page loads,
  // and #account-content is still `hidden` at that instant, waiting on
  // GET /api/account. So this does it by hand instead, the first time
  // this page's real content is actually showing (right here) -- once
  // only, so a later rebuild (e.g. after Join succeeds) doesn't re-jump
  // a reader who has since scrolled somewhere else on their own. The
  // brief highlight this applies (.docs-search-landed, from search.css
  // -- still loaded by this page for exactly this and its scroll-margin
  // rule, see account.html's own comment on that link) is the same one
  // a search result jump uses on /docs, /rules and /account did before
  // Matt had the search box itself removed from this page.
  if (!handledInitialHash && location.hash.length > 1) {
    handledInitialHash = true;
    const id = decodeURIComponent(location.hash.slice(1));
    const target = document.getElementById(id);
    if (target && !target.closest('[hidden]')) {
      target.scrollIntoView({ block: 'start' });
      target.classList.add('docs-search-landed');
      setTimeout(() => target.classList.remove('docs-search-landed'), 1600);
    }
  }
}

// ---- Player-section gate ---------------------------------------------
//
// Everything scoped to a linked player (radios, troubleshooting,
// check-in health/name, team, stats, check-in history, honors) lives
// inside #account-player-groups, plus the API key panel down in
// Security (rotate-key 404s with no player -- see
// app/account_api.py's POST /api/account/rotate-key docstring). An
// account with no linked player never sees any of these error out --
// it sees the same one-line explanation #account-no-player-note
// already gives, pointing back up at the Player panel's connect form.
function applyPlayerGate(hasPlayer) {
  document.getElementById('account-player-groups').hidden = !hasPlayer;
  document.getElementById('account-no-player-note').hidden = hasPlayer;
  document.getElementById('account-key-panel').hidden = !hasPlayer;

  // The rail and the search index both depend on exactly what this
  // just decided (Radios & troubleshooting / Play appear or vanish as
  // a pair) -- refresh right here, once, rather than trusting every
  // caller of applyPlayerGate() to remember to do it separately. See
  // refreshAccountNav()'s own comment for the rest of its call sites.
  refreshAccountNav();
}

// ---- Sessions (GET /api/account's own sessions array) ---------------------

function renderSessions(sessions) {
  const list = document.getElementById('account-sessions');
  list.replaceChildren();
  if (!sessions || sessions.length === 0) {
    const li = document.createElement('li');
    li.className = 'account-sessions-empty';
    li.textContent = 'No active sessions.';
    list.appendChild(li);
    return;
  }
  sessions.forEach((session) => {
    const li = document.createElement('li');
    li.className = 'account-session-item';

    const topLine = document.createElement('div');
    topLine.className = 'account-session-top';
    const labelSpan = document.createElement('span');
    // device_label is a short "<Browser> on <OS>" string produced
    // server-side by app/device_label.py -- never a raw User-Agent
    // (fingerprinting risk) and never an IP address (not stored at
    // all anymore; see account_session's own comment in app/db.py).
    // textContent, not innerHTML: this value is attacker-influenced
    // (derived from a request header) and must never be parsed as
    // markup, the same reasoning every other dynamic value on this
    // page already follows.
    labelSpan.textContent = session.device_label || 'Unknown device';
    topLine.appendChild(labelSpan);
    if (session.current) {
      const tag = document.createElement('span');
      tag.className = 'account-session-current-tag';
      tag.textContent = 'This device';
      topLine.appendChild(tag);
    }
    li.appendChild(topLine);

    const detailLine = document.createElement('div');
    detailLine.className = 'account-identity-detail';
    // No IP address to append anymore -- created/last-seen timestamps
    // plus the device label above are enough to tell one session from
    // another without keeping an address around.
    detailLine.textContent =
      `Signed in ${formatDate(session.created_at)} — last seen ${formatDateTime(session.last_seen_at)}`;
    li.appendChild(detailLine);

    list.appendChild(li);
  });
}

function showSessionError(message) {
  const el = document.getElementById('account-session-error');
  el.textContent = message;
  el.hidden = false;
}

async function handleLogout() {
  const btn = document.getElementById('account-logout-btn');
  btn.disabled = true;
  try {
    const res = await fetch('/api/account/logout', { method: 'POST' });
    if (!res.ok) {
      showSessionError('Something went wrong signing out. Try again.');
      btn.disabled = false;
      return;
    }
    // The session cookie this page was reading is now cleared --
    // reload lands back here and renders the signed-out state fresh,
    // same as loading /account with no session ever existed.
    window.location.reload();
  } catch (err) {
    showSessionError('Could not reach the server. Check your connection and try again.');
    btn.disabled = false;
  }
}

async function handleLogoutAll() {
  const btn = document.getElementById('account-logout-all-btn');
  btn.disabled = true;
  try {
    const res = await fetch('/api/account/logout-all', { method: 'POST' });
    if (!res.ok) {
      showSessionError('Something went wrong signing out. Try again.');
      btn.disabled = false;
      return;
    }
    window.location.reload();
  } catch (err) {
    showSessionError('Could not reach the server. Check your connection and try again.');
    btn.disabled = false;
  }
}

// ============================================================================
// RADIOS (GET/POST /api/nodes, DELETE /api/nodes/{node_ref})
// ============================================================================

function showRadiosError(message) {
  const el = document.getElementById('account-radios-error');
  el.textContent = message;
  el.hidden = false;
}

function clearRadiosError() {
  const el = document.getElementById('account-radios-error');
  el.textContent = '';
  el.hidden = true;
}

function displayNodeRef(protocol, nodeRef) {
  return protocol === 'mt' && nodeRef && !nodeRef.startsWith('!') ? `!${nodeRef}` : nodeRef;
}

function renderRadiosList(radios) {
  const list = document.getElementById('account-radios-list');
  list.replaceChildren();

  if (!radios || radios.length === 0) {
    const li = document.createElement('li');
    li.className = 'account-radios-empty';
    // #setup-meshcore exists on /docs (frontend/docs.html) -- same
    // anchor buildMeshcoreSetupSteps()'s wording is copied from above.
    li.appendChild(document.createTextNode(
      'No radios registered yet. MeshCore radios bind themselves the first time you wardrive with '
      + 'MeshMapper set up — see the steps on the ',
    ));
    const docsLink = document.createElement('a');
    docsLink.href = '/docs#setup-meshcore';
    docsLink.textContent = 'Docs page';
    li.appendChild(docsLink);
    li.appendChild(document.createTextNode('.'));
    list.appendChild(li);
    return;
  }

  radios.forEach((radio) => {
    const li = document.createElement('li');
    li.className = 'account-radios-item';

    const label = document.createElement('span');
    const refText = `${PROTOCOL_LABELS[radio.protocol] || radio.protocol} ${displayNodeRef(radio.protocol, radio.node_ref)}`;
    if (radio.name) {
      // Radio name is user-controlled text: textContent only.
      label.textContent = radio.name;
    }
    const ref = document.createElement('span');
    ref.className = 'account-radios-item-ref';
    ref.textContent = refText;
    label.appendChild(ref);
    li.appendChild(label);

    const detail = document.createElement('span');
    detail.className = 'account-radios-item-detail';
    detail.textContent = `bound ${formatDate(radio.bound_at)}`;
    li.appendChild(detail);

    const removeBtn = document.createElement('button');
    removeBtn.type = 'button';
    removeBtn.textContent = 'Remove';
    removeBtn.addEventListener('click', () => handleRemoveRadio(radio.protocol, radio.node_ref, removeBtn));
    li.appendChild(removeBtn);

    list.appendChild(li);
  });
}

// Shared response handling for the add/remove radio calls -- both
// routes sit behind the exact same session-cookie authentication.
// Returns true if the caller should stop (an error was shown already).
function handleRadiosApiError(res, data) {
  if (res.status === 409) {
    // The one conflict this form can hit: someone else already
    // registered this exact node_ref. Surfaced verbatim -- the server
    // message already says exactly this -- rather than folded into a
    // generic failure, per this page's own requirement to make that
    // case clear rather than a plain error.
    showRadiosError((data && data.error) || 'That radio is already registered to another player.');
    return true;
  }
  if (res.status === 429) {
    showRadiosError('Too many changes, too fast. Wait a moment and try again.');
    return true;
  }
  if (!res.ok) {
    const message = (data && typeof data.error === 'string')
      ? data.error
      : 'Something went wrong. Try again in a moment.';
    showRadiosError(message);
    return true;
  }
  return false;
}

async function handleRemoveRadio(protocol, nodeRef, button) {
  clearRadiosError();
  button.disabled = true;
  try {
    const url = `/api/nodes/${encodeURIComponent(nodeRef)}?protocol=${encodeURIComponent(protocol)}`;
    const res = await fetch(url, { method: 'DELETE' });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (handleRadiosApiError(res, data)) { button.disabled = false; return; }
    renderRadiosList(data.radios);
  } catch (err) {
    showRadiosError('Could not reach the server. Check your connection and try again.');
    button.disabled = false;
  }
}

function setupAddRadioProtocolToggle() {
  const select = document.getElementById('f-account-add-protocol');
  const publicKeyField = document.getElementById('account-add-public-key-field');
  const apply = () => { publicKeyField.hidden = select.value !== 'mt'; };
  select.addEventListener('change', apply);
  apply();
}

async function handleAddRadioSubmit(e) {
  e.preventDefault();
  clearRadiosError();

  const protocol = document.getElementById('f-account-add-protocol').value;
  const nodeRefInput = document.getElementById('f-account-add-node-ref');
  const nodeRef = nodeRefInput.value.trim();
  if (!nodeRef) {
    showRadiosError('Enter the radio’s node ID.');
    return;
  }
  const publicKeyInput = document.getElementById('f-account-add-public-key');
  const publicKey = protocol === 'mt' ? publicKeyInput.value.trim() : '';

  const body = { protocol, node_ref: nodeRef };
  if (publicKey) body.public_key = publicKey;

  const submitBtn = document.getElementById('account-add-radio-submit');
  submitBtn.disabled = true;
  try {
    const res = await fetch('/api/nodes', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (handleRadiosApiError(res, data)) return;
    renderRadiosList(data.radios);
    nodeRefInput.value = '';
    publicKeyInput.value = '';
  } catch (err) {
    showRadiosError('Could not reach the server. Check your connection and try again.');
  } finally {
    submitBtn.disabled = false;
  }
}

async function loadRadios() {
  try {
    const res = await fetch('/api/nodes');
    if (!res.ok) return;
    const data = await res.json();
    renderRadiosList(data.radios);
  } catch (err) {
    // Quiet -- the add/remove form still works from an empty list; a
    // background load failure here is not worth its own error banner.
  }
}

// ============================================================================
// TROUBLESHOOTING / SETUP CHECK (POST /api/mc/status)
// ============================================================================

function buildCountersTable(today, week, labels) {
  const table = document.createElement('table');
  table.className = 'account-table';

  const thead = document.createElement('thead');
  const headRow = document.createElement('tr');
  ['', 'Today', 'Last 7 days'].forEach((h) => {
    const th = document.createElement('th');
    th.textContent = h;
    headRow.appendChild(th);
  });
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = document.createElement('tbody');
  labels.forEach(([key, label]) => {
    const tr = document.createElement('tr');
    const rowHead = document.createElement('th');
    rowHead.scope = 'row';
    rowHead.textContent = label;
    tr.appendChild(rowHead);
    [today, week].forEach((row) => {
      const td = document.createElement('td');
      td.textContent = String((row && row[key]) ?? 0);
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  return table;
}

const MC_COUNTER_LABELS = [
  ['accepted', 'Accepted'],
  ['duplicate', 'Duplicate'],
  ['out_of_area', 'Out of area'],
  ['no_repeaters', 'No repeaters heard'],
  ['bad_coord', 'Bad coordinates'],
  ['no_contact', 'No contact key'],
  ['wrong_owner', 'Wrong owner'],
  ['unknown_type', 'Unknown ping type'],
  ['batches', 'Batches'],
];

const MT_COUNTER_LABELS = [
  ['accepted', 'Accepted'],
  ['duplicate', 'Duplicate'],
  ['out_of_area', 'Out of area'],
  ['no_repeaters', 'No feeder heard'],
  ['bad_coord', 'Bad coordinates'],
  ['low_precision', 'Low position precision'],
  ['implausible_speed', 'Implausible speed'],
];

function buildLabel(text) {
  const label = document.createElement('div');
  label.className = 'account-panel-subtitle';
  label.textContent = text;
  return label;
}

function renderStatusResult(data) {
  const panel = document.getElementById('account-status-result');
  panel.replaceChildren();
  panel.hidden = false;

  const radios = Array.isArray(data.radios) ? data.radios : [];
  const hasMc = radios.some((r) => r.protocol === 'mc');
  const hasMt = radios.some((r) => r.protocol === 'mt');

  if (hasMc) {
    const diagnosis = document.createElement('div');
    const code = data.diagnosis && data.diagnosis.code;
    diagnosis.className = 'account-diagnosis ' + (code === 'ok' ? 'account-diagnosis-ok' : 'account-diagnosis-attention');
    diagnosis.textContent = (data.diagnosis && data.diagnosis.message) || '';
    panel.appendChild(diagnosis);

    panel.appendChild(buildLabel('MeshCore'));
    const summary = document.createElement('p');
    summary.className = 'account-hint';
    summary.textContent = `Last batch ${relativeTimeFromEpoch(data.last_batch_at)}. Squares held: ${data.squares_held}.`;
    panel.appendChild(summary);
    panel.appendChild(buildCountersTable(data.today, data.last_7_days, MC_COUNTER_LABELS));
  }

  if (hasMt && data.mt) {
    if (hasMc) {
      const divider = document.createElement('hr');
      divider.className = 'account-divider';
      panel.appendChild(divider);
    }
    const mt = data.mt;
    const mtCode = mt.diagnosis && mt.diagnosis.code;
    const mtDiagnosis = document.createElement('div');
    mtDiagnosis.className = 'account-diagnosis ' + (mtCode === 'mt_ok' ? 'account-diagnosis-ok' : 'account-diagnosis-attention');
    mtDiagnosis.textContent = (mt.diagnosis && mt.diagnosis.message) || '';
    panel.appendChild(mtDiagnosis);

    panel.appendChild(buildLabel('Meshtastic'));
    const summary = document.createElement('p');
    summary.className = 'account-hint';
    summary.textContent = `Last heard ${relativeTimeFromEpoch(mt.last_heard_at)}. Squares held: ${mt.squares_held}.`;
    panel.appendChild(summary);
    panel.appendChild(buildCountersTable(mt.today, mt.last_7_days, MT_COUNTER_LABELS));
  }

  if (!hasMc && !hasMt) {
    const note = document.createElement('p');
    note.className = 'account-hint';
    note.textContent = 'No radios registered yet — add one above, then check again.';
    panel.appendChild(note);
  }
}

function showStatusError(message) {
  const el = document.getElementById('account-status-error');
  el.textContent = message;
  el.hidden = false;
}

async function handleStatusCheck() {
  const btn = document.getElementById('account-status-check-btn');
  const errEl = document.getElementById('account-status-error');
  errEl.hidden = true;
  btn.disabled = true;
  btn.textContent = 'Checking...';
  try {
    const res = await fetch('/api/mc/status', { method: 'POST' });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      const message = (data && typeof data.error === 'string')
        ? data.error
        : 'Something went wrong. Try again in a moment.';
      showStatusError(message);
      return;
    }
    renderStatusResult(data);
  } catch (err) {
    showStatusError('Could not reach the server. Check your connection and try again.');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Check now';
  }
}

// ============================================================================
// WHY MY CHECK-INS MAY NOT BE COUNTING (GET /api/account/checkin-health)
// ============================================================================

const CONTACT_STATUS_LABELS = {
  resolved: 'Resolved',
  not_in_directory: 'Not in directory',
  key_ambiguous: 'Key matches more than one entry',
  name_ambiguous: 'Name shared by more than one radio',
  bound: 'Bound',
};

// Which contact statuses read as "ok" (green) at the per-radio level --
// one place, reused below instead of re-deriving the same check twice.
// 'bound' (Meshtastic) is the equivalent of 'resolved' (MeshCore): both
// mean "eligible by construction," not "already credited" -- see
// app/account_api.py's _checkin_contacts_status() docstring.
const CONTACT_STATUS_OK = new Set(['resolved', 'bound']);

// The order boards render in -- same order GET /api/account/stats and
// this endpoint's own boards dict use everywhere else on this page.
const CHECKIN_HEALTH_BOARD_ORDER = ['mc', 'mt'];

// data.boards[protocol].state is the headline
// app/account_api.py's _diagnose_checkin_health() computed for that
// board: 'credited' (an award actually exists for the most recent net
// -- the ONLY state that's really "fine") plus several attention
// states, each with .summary already written as one concrete next
// step. This function's job is just to lay each board's headline out
// and, underneath it, list this player's own bound contacts for that
// board (unchanged shape) for anyone who wants the per-radio detail
// behind the headline -- it does not re-derive "is this okay," that
// decision already happened server-side against real award data, not
// against anything this function could infer from contacts alone (see
// this endpoint's own docstring for why that used to be the bug, and
// why it used to be MeshCore-only).
function renderCheckinHealth(data) {
  const panel = document.getElementById('account-checkin-health-result');
  panel.replaceChildren();
  panel.hidden = false;

  const boards = data.boards || {};
  let renderedAny = false;

  CHECKIN_HEALTH_BOARD_ORDER.forEach((protocol) => {
    const board = boards[protocol];
    if (!board) return;

    if (renderedAny) {
      const divider = document.createElement('hr');
      divider.className = 'account-divider';
      panel.appendChild(divider);
    }
    renderedAny = true;

    const summary = document.createElement('div');
    summary.className = 'account-diagnosis ' + (board.state === 'credited' ? 'account-diagnosis-ok' : 'account-diagnosis-attention');
    summary.textContent = board.summary || '';
    panel.appendChild(summary);

    panel.appendChild(buildLabel(PROTOCOL_LABELS[protocol] || protocol));

    if (board.contacts && board.contacts.length > 0) {
      const list = document.createElement('ul');
      list.className = 'account-contacts-list';
      board.contacts.forEach((c) => {
        const li = document.createElement('li');
        li.className = 'account-contacts-item';

        const top = document.createElement('div');
        top.className = 'account-contacts-item-top';
        const ref = document.createElement('span');
        ref.className = 'account-mono';
        ref.textContent = c.node_ref;
        top.appendChild(ref);
        const status = document.createElement('span');
        status.className = 'account-contact-status ' + (CONTACT_STATUS_OK.has(c.status) ? 'account-contact-status-ok' : 'account-contact-status-attention');
        status.textContent = CONTACT_STATUS_LABELS[c.status] || c.status;
        top.appendChild(status);
        li.appendChild(top);

        if (c.resolved_name) {
          const nameLine = document.createElement('div');
          nameLine.className = 'account-hint';
          nameLine.textContent = `Resolves as: ${c.resolved_name}`;
          li.appendChild(nameLine);
        }

        const explanation = document.createElement('p');
        explanation.className = 'account-hint';
        explanation.textContent = c.explanation;
        li.appendChild(explanation);

        list.appendChild(li);
      });
      panel.appendChild(list);
    }
  });
}

function showCheckinHealthError(message) {
  const el = document.getElementById('account-checkin-health-error');
  el.textContent = message;
  el.hidden = false;
}

async function handleCheckinHealthCheck() {
  const btn = document.getElementById('account-checkin-health-btn');
  const errEl = document.getElementById('account-checkin-health-error');
  errEl.hidden = true;
  btn.disabled = true;
  btn.textContent = 'Checking...';
  try {
    const res = await fetch('/api/account/checkin-health');
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      const message = (data && typeof data.error === 'string')
        ? data.error
        : 'Something went wrong. Try again in a moment.';
      showCheckinHealthError(message);
      return;
    }
    renderCheckinHealth(data);
  } catch (err) {
    showCheckinHealthError('Could not reach the server. Check your connection and try again.');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Check now';
  }
}

// ============================================================================
// CONFIRM MY NODE (POST /api/checkin/confirm/start, GET .../status,
// POST .../accept, DELETE /api/checkin/confirm)
// ============================================================================
//
// Replaces the old typed fallback-name form (GET/POST/DELETE
// /api/checkin/name, retired -- nobody had one registered, so there
// was no migration to carry forward). That form let a player type
// whatever name they believed their radio posted under, which quietly
// went stale the moment a radio's on-mesh name drifted from it. This
// instead proves possession live, right now, on whichever protocol the
// player picks from the "Radio type" dropdown (see frontend/
// account.html's own comment on this section) -- ONE form, ONE
// button, the dropdown the only thing that changes what pressing it
// does:
//
//   - MeshCore: the player types the name their radio shows RIGHT NOW,
//     triggers an advert, and picks their node out of whatever adverts
//     arrive during a five-minute window -- proof of live possession,
//     not a typed guess. Full mechanics (the baseline snapshot, why a
//     bare name match isn't enough proof on its own) live in
//     app/checkin_api.py's node-confirmation section and app/db.py's
//     mc_node_confirmation comment.
//   - Meshtastic: no name to type at all -- the button issues a short,
//     one-time broadcast CODE (app/checkin.py's Meshtastic node-
//     confirmation section), the player sends that exact text on their
//     mesh, and MeshWars watches for whichever node id it arrived
//     from. The code itself is the proof; there's nothing to compare
//     it against.
//
// Both protocols share every state past submission -- idle -> waiting
// -> (candidates found) -> bound, with cancel/expire dropping back to
// idle from any point past start -- and every timer/poll/teardown
// mechanism below. Only the render functions branch on `data.protocol`
// (as reported by GET .../status, and by the start response) to draw
// the protocol-specific parts: MeshCore's advert instructions and
// public-key/role candidate details, versus Meshtastic's issued code
// and node-id candidate details.
// Server throttles its own upstream scan to one per 8s (see
// app/checkin_api.py's _scan_cache comment) -- polling every 5s here
// is safely inside that, so a poll never goes to waste but also never
// pushes on a scan that's about to be answered from cache anyway.
const CHECKIN_CONFIRM_POLL_MS = 5000;

// Two independent timers, both cleared together by
// stopCheckinConfirmPolling() -- the 5s one re-fetches status, the 1s
// one only redraws the on-screen countdown between fetches so it
// doesn't visibly stall between polls.
let checkinConfirmPollTimer = null;
let checkinConfirmCountdownTimer = null;
// epoch seconds of the currently open window, or null when none is
// open -- doubles as "are we actively watching" (tickCheckinConfirm
// Countdown and the 'none' branch of applyCheckinConfirmStatus both
// read it) so there's no separate boolean to keep in sync with it.
let checkinConfirmExpiresAt = null;

function showCheckinConfirmError(message) {
  const el = document.getElementById('account-checkin-confirm-error');
  el.textContent = message;
  el.hidden = false;
}

function clearCheckinConfirmError() {
  const el = document.getElementById('account-checkin-confirm-error');
  el.textContent = '';
  el.hidden = true;
}

function stopCheckinConfirmPolling() {
  if (checkinConfirmPollTimer) { clearInterval(checkinConfirmPollTimer); checkinConfirmPollTimer = null; }
  if (checkinConfirmCountdownTimer) { clearInterval(checkinConfirmCountdownTimer); checkinConfirmCountdownTimer = null; }
}

// Same pattern setupAddRadioProtocolToggle() already uses for the "My
// radios" form's own protocol select -- toggle a field's `hidden`
// property off the dropdown's current value, both on 'change' and once
// up front so the idle form starts consistent with whatever option is
// marked `selected` in the HTML. Meshtastic needs no typed name at all
// (see this section's header comment), so that's the one field this
// toggles; nothing else in the form depends on the protocol choice.
function setupCheckinConfirmProtocolToggle() {
  const select = document.getElementById('f-account-checkin-confirm-protocol');
  const nameField = document.getElementById('account-checkin-confirm-name-field');
  const apply = () => { nameField.hidden = select.value === 'mt'; };
  select.addEventListener('change', apply);
  apply();
}

// mm:ss, not the day/hour/minute granularity frontend/mc.js's own
// formatCountdown() uses -- that one's built for season-length
// windows; this window is five minutes, so seconds matter.
function formatCheckinConfirmCountdown(secondsRemaining) {
  const clamped = Math.max(0, secondsRemaining);
  const mins = Math.floor(clamped / 60);
  const secs = clamped % 60;
  return `${mins}:${String(secs).padStart(2, '0')}`;
}

function tickCheckinConfirmCountdown() {
  const el = document.getElementById('account-checkin-confirm-countdown');
  if (!el || !checkinConfirmExpiresAt) return;
  const remaining = checkinConfirmExpiresAt - Math.floor(Date.now() / 1000);
  if (remaining <= 0) {
    // Don't wait for the next 5s poll to say so -- the clock reaching
    // zero is itself proof the window closed.
    renderCheckinConfirmExpired();
    return;
  }
  el.textContent = `Window closes in ${formatCheckinConfirmCountdown(remaining)}`;
}

// Starts both timers together -- called once, right after start()
// succeeds or when loadCheckinConfirmStatus() finds a window already
// open from a previous page load. Guards against a double-start (e.g.
// a resumed page load racing a fresh submit) by clearing first.
function startCheckinConfirmWatching() {
  stopCheckinConfirmPolling();
  checkinConfirmPollTimer = setInterval(pollCheckinConfirmStatus, CHECKIN_CONFIRM_POLL_MS);
  checkinConfirmCountdownTimer = setInterval(tickCheckinConfirmCountdown, 1000);
}

function renderCheckinConfirmIdle() {
  stopCheckinConfirmPolling();
  checkinConfirmExpiresAt = null;
  // Re-showing the whole form (dropdown included) is what makes the
  // "Radio type" choice changeable again -- see frontend/account.html's
  // own comment on this section for why there's no separate disabled
  // state to manage: the dropdown is simply unreachable, hidden inside
  // this same form, for as long as a window is open past this point.
  document.getElementById('account-checkin-confirm-start-form').hidden = false;
  const result = document.getElementById('account-checkin-confirm-result');
  result.replaceChildren();
  result.hidden = true;
}

function renderCheckinConfirmWaiting(data) {
  document.getElementById('account-checkin-confirm-start-form').hidden = true;
  checkinConfirmExpiresAt = data.expires_at;

  const result = document.getElementById('account-checkin-confirm-result');
  result.replaceChildren();
  result.hidden = false;

  if (data.protocol === 'mt') {
    // GET .../status now echoes the issued code back (app/checkin_api.py's
    // confirm_status docstring: it's about to go out in the clear on an
    // open mesh anyway, and status is already scoped to the caller's own
    // window), so a page reload mid-window recovers it here exactly the
    // same way it recovers everything else about this window -- no
    // separate client-side cache to keep in sync, and no "we lost the
    // code" dead end to design around.
    //
    // Prominent and copyable, per this section's own design: sized
    // up (.account-checkin-confirm-code-row) from the same
    // input+Copy-button look buildCopyRow() already gives the
    // API key and join link elsewhere on this page, so a player can
    // read it at a glance or copy it without retyping by hand.
    const codeRow = buildCopyRow(data.code);
    codeRow.classList.add('account-checkin-confirm-code-row');
    result.appendChild(codeRow);

    const instructions = document.createElement('p');
    instructions.className = 'account-hint';
    instructions.textContent = 'Send that exact text as a message on your mesh now — any channel, and it can be part of a longer sentence. We watch for it and show you which node it came from below.';
    result.appendChild(instructions);
  } else {
    const instructions = document.createElement('p');
    instructions.className = 'account-hint';
    instructions.textContent = 'Trigger an advert on that radio now — most MeshCore devices send one from a long-press of the side button, or a "Send Advert" / "Flood Advert" menu item.';
    result.appendChild(instructions);

    if (data.baseline_count > 0) {
      // Other nodes were already posting under this exact name before
      // this window opened -- none of THEM count as proof (see this
      // section's own header comment), but the player should still
      // expect to see more than just their own node show up below.
      const baselineNote = document.createElement('p');
      baselineNote.className = 'account-hint';
      baselineNote.textContent = `${data.baseline_count} other node${data.baseline_count !== 1 ? 's' : ''} on the mesh already carr${data.baseline_count !== 1 ? 'y' : 'ies'} that name -- expect more than one candidate below once yours adverts.`;
      result.appendChild(baselineNote);
    }
  }

  const countdown = document.createElement('p');
  countdown.id = 'account-checkin-confirm-countdown';
  countdown.className = 'account-checkin-confirm-countdown';
  result.appendChild(countdown);
  tickCheckinConfirmCountdown();

  const cancelBtn = document.createElement('button');
  cancelBtn.type = 'button';
  cancelBtn.className = 'account-link-btn';
  cancelBtn.textContent = 'Cancel';
  cancelBtn.addEventListener('click', handleCheckinConfirmCancel);
  result.appendChild(cancelBtn);
}

function renderCheckinConfirmCandidates(data) {
  document.getElementById('account-checkin-confirm-start-form').hidden = true;
  checkinConfirmExpiresAt = data.expires_at;

  const result = document.getElementById('account-checkin-confirm-result');
  result.replaceChildren();
  result.hidden = false;

  const isMt = data.protocol === 'mt';

  const prompt = document.createElement('p');
  prompt.className = 'account-hint';
  prompt.textContent = isMt
    ? 'We heard the following nodes send that code. Pick yours:'
    : 'We heard the following nodes adverting under that name. Pick yours:';
  result.appendChild(prompt);

  const countdown = document.createElement('p');
  countdown.id = 'account-checkin-confirm-countdown';
  countdown.className = 'account-checkin-confirm-countdown';
  result.appendChild(countdown);
  tickCheckinConfirmCountdown();

  const list = document.createElement('ul');
  list.className = 'account-checkin-candidates-list';
  (data.candidates || []).forEach((cand) => {
    const li = document.createElement('li');
    li.className = 'account-checkin-candidate-item';

    const top = document.createElement('div');
    top.className = 'account-checkin-candidate-top';
    const name = document.createElement('span');
    // Meshtastic candidates carry a name only when node_seen already
    // recognizes that node id (app/checkin.py's
    // mt_confirm_scan_all_connectors) -- fall back to the node_ref
    // itself rather than showing a blank label.
    name.textContent = isMt ? (cand.name || cand.node_ref) : cand.name;
    top.appendChild(name);
    if (!isMt) {
      // No role concept on the Meshtastic side (mt_confirm_scan_all_
      // connectors carries no such field) -- MeshCore-only, same as
      // the public-key detail below.
      const role = document.createElement('span');
      role.className = 'account-hint';
      role.textContent = cand.role || '';
      top.appendChild(role);
    }
    li.appendChild(top);

    const detail = document.createElement('p');
    detail.className = 'account-hint';
    if (isMt) {
      detail.textContent = `${cand.node_ref} · heard ${relativeTimeFromEpoch(cand.last_heard)}`;
    } else {
      const shortKey = cand.public_key ? `${cand.public_key.slice(0, 8)}…${cand.public_key.slice(-4)}` : 'unknown key';
      detail.textContent = `${cand.node_ref} · ${shortKey} · heard ${relativeTimeFromEpoch(cand.last_heard)}`;
    }
    li.appendChild(detail);

    const claimBtn = document.createElement('button');
    claimBtn.type = 'button';
    if (cand.already_claimed) {
      // Visibly disabled and labelled, not just left off the list --
      // the player still needs to see it was heard, and understand why
      // it's not clickable, rather than wonder if their node is
      // missing entirely. already_claimed means claimed by SOMEONE
      // ELSE -- the caller's own radio is never flagged this way (see
      // app/checkin_api.py's _node_ref_owners docstring), so this
      // label is never wrong about whose it is.
      claimBtn.textContent = 'Already registered to someone else';
      claimBtn.disabled = true;
      claimBtn.className = 'account-checkin-candidate-claimed';
    } else if (cand.already_yours) {
      // The third state neither of the other two branches covers:
      // this candidate is already bound to the CALLER themself (a
      // prior accept, or data that came across already bound). Not an
      // available pick, and definitely not described as another
      // player's -- stays clickable rather than disabled, since
      // accept already treats re-confirming a radio the caller already
      // owns as a no-op success (app/checkin_api.py's confirm_accept
      // docstring), so clicking through just re-confirms what's
      // already true.
      claimBtn.textContent = 'Already registered to you';
      claimBtn.className = 'account-checkin-candidate-mine';
      const identifier = isMt ? cand.node_ref : cand.public_key;
      claimBtn.addEventListener('click', () => handleCheckinConfirmAccept(data.protocol, identifier, claimBtn));
    } else {
      claimBtn.textContent = 'This is mine';
      claimBtn.className = 'account-checkin-confirm-btn';
      // Which identifier to send back on accept differs by protocol
      // (app/checkin_api.py's confirm_accept: `public_key` for mc,
      // `node_ref` for mt) -- handleCheckinConfirmAccept takes both
      // the protocol and the identifier so it never has to guess which
      // shape a candidate came in.
      const identifier = isMt ? cand.node_ref : cand.public_key;
      claimBtn.addEventListener('click', () => handleCheckinConfirmAccept(data.protocol, identifier, claimBtn));
    }
    li.appendChild(claimBtn);

    list.appendChild(li);
  });
  result.appendChild(list);

  const cancelBtn = document.createElement('button');
  cancelBtn.type = 'button';
  cancelBtn.className = 'account-link-btn';
  cancelBtn.textContent = 'Cancel';
  cancelBtn.addEventListener('click', handleCheckinConfirmCancel);
  result.appendChild(cancelBtn);
}

function renderCheckinConfirmBound(nodeRef) {
  stopCheckinConfirmPolling();
  checkinConfirmExpiresAt = null;
  document.getElementById('account-checkin-confirm-start-form').hidden = true;

  const result = document.getElementById('account-checkin-confirm-result');
  result.replaceChildren();
  result.hidden = false;

  const done = document.createElement('div');
  done.className = 'account-diagnosis account-diagnosis-ok';
  done.textContent = `Bound to ${nodeRef}. Check-ins from that node now count toward you.`;
  result.appendChild(done);

  const again = document.createElement('button');
  again.type = 'button';
  again.className = 'account-link-btn';
  again.textContent = 'Confirm another node';
  again.addEventListener('click', renderCheckinConfirmIdle);
  result.appendChild(again);
}

function renderCheckinConfirmExpired() {
  stopCheckinConfirmPolling();
  checkinConfirmExpiresAt = null;
  document.getElementById('account-checkin-confirm-start-form').hidden = true;

  const result = document.getElementById('account-checkin-confirm-result');
  result.replaceChildren();
  result.hidden = false;

  const msg = document.createElement('p');
  msg.className = 'account-hint';
  msg.textContent = 'That confirmation window closed without a match. Start again below.';
  result.appendChild(msg);

  const again = document.createElement('button');
  again.type = 'button';
  again.className = 'account-checkin-confirm-btn';
  again.textContent = 'Start again';
  again.addEventListener('click', renderCheckinConfirmIdle);
  result.appendChild(again);
}

// Shared by the initial page-load resume (loadCheckinConfirmStatus)
// and every 5s poll (pollCheckinConfirmStatus) -- both just hand their
// fetched status here and let it pick the render function.
function applyCheckinConfirmStatus(data) {
  if (data.state === 'waiting') {
    renderCheckinConfirmWaiting(data);
  } else if (data.state === 'found') {
    renderCheckinConfirmCandidates(data);
  } else if (checkinConfirmExpiresAt) {
    // 'none', but we were watching a window a moment ago -- it closed
    // (expired server-side) between polls without an accept. A bare
    // 'none' with nothing previously open (the very first status check
    // on page load) is just "idle," not "expired," so that case is
    // handled separately by loadCheckinConfirmStatus rather than here.
    renderCheckinConfirmExpired();
  }
}

async function pollCheckinConfirmStatus() {
  try {
    const res = await fetch('/api/checkin/confirm/status');
    if (!res.ok) return; // transient failure -- next poll retries; don't tear down mid-advert over one bad response
    const data = await res.json();
    applyCheckinConfirmStatus(data);
  } catch (err) {
    // Quiet, same reasoning -- a single network hiccup should not
    // interrupt someone mid-advert.
  }
}

// Run once on page load so a reload mid-window resumes watching
// instead of silently dropping back to a blank idle form while the
// window is still open server-side.
async function loadCheckinConfirmStatus() {
  try {
    const res = await fetch('/api/checkin/confirm/status');
    if (!res.ok) return;
    const data = await res.json();
    if (data.state === 'waiting' || data.state === 'found') {
      applyCheckinConfirmStatus(data);
      startCheckinConfirmWatching();
    }
    // 'none' -- nothing to resume; the idle form is already what
    // account.html renders by default.
  } catch (err) {
    // Quiet -- same as loadRadios(): the idle form still works even if
    // this background check fails.
  }
}

async function handleCheckinConfirmStart(e) {
  e.preventDefault();
  clearCheckinConfirmError();

  const protocol = document.getElementById('f-account-checkin-confirm-protocol').value;
  const body = { protocol };

  // MeshCore needs the typed name; Meshtastic needs nothing from the
  // player at all -- the server issues the code (see this section's
  // header comment).
  if (protocol === 'mc') {
    const input = document.getElementById('f-account-checkin-confirm-name');
    const name = input.value.trim();
    if (!name) {
      showCheckinConfirmError('Enter the name your radio shows on the mesh.');
      return;
    }
    body.name = name;
  }

  const btn = document.getElementById('account-checkin-confirm-start-btn');
  btn.disabled = true;
  btn.textContent = 'Starting...';
  try {
    const res = await fetch('/api/checkin/confirm/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      showCheckinConfirmError((data && data.error) || 'Something went wrong. Try again in a moment.');
      return;
    }
    // The response shape already carries `protocol` (the server
    // default is 'mc' if omitted, but we always send it explicitly
    // above) and, for 'mt', `code` -- renderCheckinConfirmWaiting reads
    // both straight off `data`, so it stays in sync with whichever
    // window the server actually opened, the same as a resumed
    // status poll after a reload.
    renderCheckinConfirmWaiting(data);
    startCheckinConfirmWatching();
  } catch (err) {
    showCheckinConfirmError('Could not reach the server. Check your connection and try again.');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Confirm my node';
  }
}

async function handleCheckinConfirmCancel() {
  clearCheckinConfirmError();
  try {
    await fetch('/api/checkin/confirm', { method: 'DELETE' });
  } catch (err) {
    // Quiet -- the window expires server-side on its own timer even if
    // this DELETE never lands, so a failed cancel request here is not
    // worth surfacing; the UI already drops back to idle below.
  }
  renderCheckinConfirmIdle();
}

async function handleCheckinConfirmAccept(protocol, identifier, button) {
  clearCheckinConfirmError();
  button.disabled = true;
  const original = button.textContent;
  button.textContent = 'Binding...';
  // Which body field the server expects differs by protocol
  // (app/checkin_api.py's confirm_accept: `public_key` for mc,
  // `node_ref` for mt) -- `identifier` is whichever value
  // renderCheckinConfirmCandidates already picked off the matching
  // candidate for this protocol.
  const body = protocol === 'mt' ? { node_ref: identifier } : { public_key: identifier };
  try {
    const res = await fetch('/api/checkin/confirm/accept', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (res.status === 409) {
      // The one conflict this can hit: someone else already claimed
      // this exact node. Surfaced verbatim -- the server message
      // already says exactly this plainly -- rather than a generic
      // failure, so it reads as an expected outcome, not an error.
      showCheckinConfirmError((data && data.error) || 'That node is already registered to another player.');
      button.disabled = false;
      button.textContent = original;
      return;
    }
    if (!res.ok) {
      showCheckinConfirmError((data && data.error) || 'Something went wrong. Try again in a moment.');
      button.disabled = false;
      button.textContent = original;
      return;
    }
    renderCheckinConfirmBound(data.node_ref);
    loadRadios(); // refresh so the newly bound radio appears above without a page reload
  } catch (err) {
    showCheckinConfirmError('Could not reach the server. Check your connection and try again.');
    button.disabled = false;
    button.textContent = original;
  }
}

// ============================================================================
// MY STATS (GET /api/account/stats)
// ============================================================================

function renderBoardCard(protocol, board) {
  const card = document.createElement('div');
  card.className = 'account-stats-card';

  const title = document.createElement('div');
  title.className = 'account-panel-subtitle';
  title.textContent = PROTOCOL_LABELS[protocol] || protocol;
  card.appendChild(title);

  const rows = [
    ['Total points', board.total_points],
    ['Squares held', board.tiles_held],
    ['Check-in points', board.checkin_points],
    ['Explorer points', board.explorer_points],
    ['Nets checked in', board.nets_checked_in],
    ['Check-in streak', board.checkin_streak],
    ['Last check-in', board.last_checkin_net_date || 'never'],
    ['Last position heard', relativeTimeFromEpoch(board.last_position_ts)],
  ];

  const dl = document.createElement('dl');
  dl.className = 'account-stats-dl';
  rows.forEach(([label, value]) => {
    const dt = document.createElement('dt');
    dt.textContent = label;
    const dd = document.createElement('dd');
    dd.textContent = String(value);
    dl.appendChild(dt);
    dl.appendChild(dd);
  });
  card.appendChild(dl);
  return card;
}

async function loadStats() {
  const errEl = document.getElementById('account-stats-error');
  const resultEl = document.getElementById('account-stats-result');
  errEl.hidden = true;
  try {
    const res = await fetch('/api/account/stats');
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      errEl.textContent = (data && data.error) || 'Could not load your stats.';
      errEl.hidden = false;
      return;
    }
    resultEl.replaceChildren();
    const boards = data.boards || {};
    ['mc', 'mt'].forEach((protocol) => {
      if (boards[protocol]) resultEl.appendChild(renderBoardCard(protocol, boards[protocol]));
    });
    if (Object.keys(boards).length === 0) {
      const note = document.createElement('p');
      note.className = 'account-hint';
      note.textContent = 'No stats yet.';
      resultEl.appendChild(note);
    }
  } catch (err) {
    errEl.textContent = 'Could not reach the server. Check your connection and try again.';
    errEl.hidden = false;
  }
}

// ============================================================================
// MY TEAM (GET/POST /api/team)
// ============================================================================

function showTeamError(message) {
  const el = document.getElementById('account-team-error');
  el.textContent = message;
  el.hidden = false;
}

function clearTeamError() {
  const el = document.getElementById('account-team-error');
  el.textContent = '';
  el.hidden = true;
}

function closeTeamSwitchPicker() {
  pendingSwitchTeam = null;
  document.getElementById('account-team-picker-wrap').hidden = true;
  document.getElementById('account-team-confirm').hidden = true;
}

function renderTeamCurrent(team) {
  document.getElementById('account-team-current').replaceChildren(
    document.createTextNode('Current team: '),
    teamLine(team),
  );
}

function renderTeamSwitchControl() {
  const switchBtn = document.getElementById('account-team-switch-btn');
  const lockedHint = document.getElementById('account-team-locked-hint');
  if (!lastTeamStatus) return;
  switchBtn.hidden = false;
  if (lastTeamStatus.switch_available) {
    switchBtn.disabled = false;
    lockedHint.hidden = true;
  } else {
    switchBtn.disabled = true;
    lockedHint.textContent = `You already switched teams this month. You can switch again on ${formatSwitchDate(lastTeamStatus.next_switch_at)}.`;
    lockedHint.hidden = false;
  }
}

function showTeamSwitchConfirm(fromTeam, toTeam) {
  pendingSwitchTeam = toTeam;
  const box = document.getElementById('account-team-confirm');
  const title = document.getElementById('account-team-confirm-title');
  const body = document.getElementById('account-team-confirm-body');
  title.textContent = `Confirm switch to ${toTeam}?`;
  body.textContent = `You keep every point you have earned and your check-in streak. The ground you currently hold stays with ${fromTeam} — it does not come with you. You will not be able to switch teams again until ${formatSwitchDate(lastTeamStatus.next_switch_at)}.`;
  box.hidden = false;
}

function buildTeamSwitchPicker(currentTeam) {
  const wrap = document.getElementById('account-team-picker');
  wrap.replaceChildren();
  TEAM_ORDER.forEach((team) => {
    const swatch = document.createElement('button');
    swatch.type = 'button';
    swatch.className = 'account-team-swatch';
    swatch.style.setProperty('--swatch-color', TEAM_COLORS[team]);
    swatch.textContent = team;
    if (team === currentTeam) {
      swatch.disabled = true;
      swatch.title = 'Your current team';
    }
    swatch.addEventListener('click', () => {
      wrap.querySelectorAll('.account-team-swatch').forEach((b) => b.classList.remove('active'));
      swatch.classList.add('active');
      showTeamSwitchConfirm(currentTeam, team);
    });
    wrap.appendChild(swatch);
  });
}

function handleTeamSwitchBtnClick() {
  if (!lastTeamStatus || !lastTeamStatus.switch_available) return;
  clearTeamError();
  buildTeamSwitchPicker(lastTeamStatus.team);
  document.getElementById('account-team-confirm').hidden = true;
  document.getElementById('account-team-picker-wrap').hidden = false;
}

async function handleTeamSwitchConfirm() {
  clearTeamError();
  if (!pendingSwitchTeam) return;
  const toTeam = pendingSwitchTeam;
  const confirmBtn = document.getElementById('account-team-confirm-btn');
  confirmBtn.disabled = true;
  try {
    const res = await fetch('/api/team', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ team: toTeam }),
    });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      showTeamError((data && data.error) || 'Something went wrong. Try again in a moment.');
      if (res.status === 409 && data && typeof data.next_switch_at === 'number') {
        lastTeamStatus = Object.assign({}, lastTeamStatus, { switch_available: false, next_switch_at: data.next_switch_at });
        renderTeamSwitchControl();
      }
      closeTeamSwitchPicker();
      return;
    }
    renderTeamCurrent(data.team);
    if (lastAccountData && lastAccountData.player) {
      lastAccountData = Object.assign({}, lastAccountData, {
        player: Object.assign({}, lastAccountData.player, { team: data.team }),
      });
      renderPlayer(lastAccountData.player);
    }
    lastTeamStatus = { team: data.team, switch_available: false, next_switch_at: data.next_switch_at };
    closeTeamSwitchPicker();
    renderTeamSwitchControl();
    loadStats(); // team-scoped figures elsewhere on the page stay in sync
  } catch (err) {
    showTeamError('Could not reach the server. Check your connection and try again.');
  } finally {
    confirmBtn.disabled = false;
  }
}

async function loadTeamStatus() {
  try {
    const res = await fetch('/api/team');
    if (!res.ok) return;
    const data = await res.json();
    lastTeamStatus = data;
    renderTeamCurrent(data.team);
    renderTeamSwitchControl();
  } catch (err) {
    // Quiet -- the rest of the page still works without this section.
  }
}

// ============================================================================
// MY CHECK-IN HISTORY (GET /api/account/checkins)
// ============================================================================

async function loadCheckins() {
  const errEl = document.getElementById('account-checkins-error');
  const resultEl = document.getElementById('account-checkins-result');
  errEl.hidden = true;
  try {
    const res = await fetch('/api/account/checkins');
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      errEl.textContent = (data && data.error) || 'Could not load your check-in history.';
      errEl.hidden = false;
      return;
    }
    resultEl.replaceChildren();
    const checkins = data.checkins || [];
    if (checkins.length === 0) {
      const note = document.createElement('p');
      note.className = 'account-hint';
      note.textContent = 'No check-ins recorded yet.';
      resultEl.appendChild(note);
      return;
    }
    const table = document.createElement('table');
    table.className = 'account-table';
    const thead = document.createElement('thead');
    const headRow = document.createElement('tr');
    ['Date', 'Board', 'Points', 'Streak'].forEach((h) => {
      const th = document.createElement('th');
      th.textContent = h;
      headRow.appendChild(th);
    });
    thead.appendChild(headRow);
    table.appendChild(thead);
    const tbody = document.createElement('tbody');
    checkins.forEach((c) => {
      const tr = document.createElement('tr');
      [c.net_date, PROTOCOL_LABELS[c.protocol] || c.protocol, c.points, c.streak ?? '—'].forEach((v) => {
        const td = document.createElement('td');
        td.textContent = String(v);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    resultEl.appendChild(table);
  } catch (err) {
    errEl.textContent = 'Could not reach the server. Check your connection and try again.';
    errEl.hidden = false;
  }
}

// ============================================================================
// MY HONORS (GET /api/account/honors)
// ============================================================================

async function loadHonors() {
  const errEl = document.getElementById('account-honors-error');
  const list = document.getElementById('account-honors-list');
  errEl.hidden = true;
  try {
    const res = await fetch('/api/account/honors');
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      errEl.textContent = (data && data.error) || 'Could not load your honors.';
      errEl.hidden = false;
      return;
    }
    list.replaceChildren();
    const honors = data.honors || [];
    if (honors.length === 0) {
      const li = document.createElement('li');
      li.className = 'account-honors-empty';
      li.textContent = 'No honors yet.';
      list.appendChild(li);
      return;
    }
    honors.forEach((h) => {
      const li = document.createElement('li');
      li.className = 'account-honors-item';
      const title = document.createElement('div');
      title.className = 'account-identity-name';
      const strong = document.createElement('strong');
      strong.textContent = h.label;
      title.appendChild(strong);
      li.appendChild(title);
      const detail = document.createElement('div');
      detail.className = 'account-identity-detail';
      detail.textContent = `${formatMonth(h.month)} — ${PROTOCOL_LABELS[h.protocol] || h.protocol}`
        + (h.detail ? ` — ${h.detail}` : '');
      li.appendChild(detail);
      list.appendChild(li);
    });
  } catch (err) {
    errEl.textContent = 'Could not reach the server. Check your connection and try again.';
    errEl.hidden = false;
  }
}

// ============================================================================
// SECURITY: password (POST/DELETE /api/account/password)
// ============================================================================

// The form itself is one shared DOM node that physically relocates
// between three homes (see renderOwesPasswordBanner() below), but its
// error/success elements are NOT part of that moved node -- each home
// needs its own feedback shown where that home actually is. The
// Security-panel pair (#account-password-error/-success) covers both
// the banner and the plain Security-panel case (the banner sits at the
// very top of the same scroll position the page loads at, so a
// Security-panel-anchored message reads as "the thing that just
// happened" either way); the wizard step is the one home far enough
// down/away from Security that it needs its own pair
// (#account-wizard-password-error/-success in account.html) so a
// rejected submit shows up in the step the user is actually looking
// at, not off in a panel they haven't scrolled to. wizardPasswordActive
// (set/cleared by finishWizard()/completeWizard() above) says which
// pair is live at call time.
function passwordErrorEl() {
  return document.getElementById(
    wizardPasswordActive ? 'account-wizard-password-error' : 'account-password-error'
  );
}

function passwordSuccessEl() {
  return document.getElementById(
    wizardPasswordActive ? 'account-wizard-password-success' : 'account-password-success'
  );
}

function showPasswordError(message) {
  const el = passwordErrorEl();
  el.textContent = message;
  el.hidden = false;
}

function clearPasswordMessages() {
  document.getElementById('account-password-error').hidden = true;
  document.getElementById('account-password-success').hidden = true;
  document.getElementById('account-wizard-password-error').hidden = true;
  document.getElementById('account-wizard-password-success').hidden = true;
}

// Reflects whether this account is even eligible to have a password
// (a verified email identity, per POST /api/account/password's own
// docstring in app/account_api.py -- exposed to this page as each
// identity's own email_verified field, GET /api/account) and, if so,
// whether one is already set (has_password) -- current-password field,
// button label, and the remove-password option all follow from that.
function renderPasswordSection(account) {
  const hint = document.getElementById('account-password-hint');
  const form = document.getElementById('account-password-form');
  const currentField = document.getElementById('account-password-current-field');
  const newLabel = document.getElementById('account-password-new-label');
  const removeBtn = document.getElementById('account-password-remove-btn');

  const hasVerifiedEmail = (account.identities || []).some((i) => i.email_verified);
  if (!hasVerifiedEmail) {
    hint.textContent = 'Link and verify an email sign-in method (from the join page) before setting a password.';
    form.hidden = true;
    return;
  }

  if (account.has_password) {
    hint.textContent = 'Change or remove your sign-in password.';
    currentField.hidden = false;
    newLabel.textContent = 'New password';
    // Removing the password is refused by the server if this account
    // has no OTHER door left -- see app/account_api.py's DELETE
    // /api/account/password docstring. "Other doors" for THIS account
    // is exactly identities.length, the same door-counting math
    // _door_counts() runs server-side (each identity row is one door;
    // has_password's own door is the one being removed here).
    removeBtn.hidden = (account.identities || []).length < 1;
  } else {
    hint.textContent = 'Set a password so you can sign in with an email address, without needing an OAuth provider.';
    currentField.hidden = true;
    newLabel.textContent = 'Password';
    removeBtn.hidden = true;
  }
  form.hidden = false;
}

// Shows/hides the non-dismissible top-of-page prompt (GET /api/account's
// owes_password -- see app/account_api.py's _owes_password() for the
// exact rule: a verified sign-in email on file, no password yet, and no
// OTHER sign-in identity linked -- i.e. that email link is this
// account's only way in) and physically relocates the ONE
// #account-password-form between its
// possible homes -- #account-owes-password-form-slot (the banner, while
// owed), right after #account-password-form-anchor (its normal spot in
// the Security > Password panel, once it isn't), and now a third,
// #account-wizard-password-form-slot, for exactly as long as the
// sign-up wizard's own password step is showing it (wizardPasswordActive,
// set/cleared by finishWizard()/completeWizard() above). That third
// case takes priority over the banner while it's active -- the banner
// is suppressed rather than shown empty-and-duplicated next to the
// wizard's own copy of the same prompt. This is a DOM move
// (appendChild/insertAdjacentElement re-parent the existing node), not a
// clone: the form's fields, its submit handler (handlePasswordSubmit,
// wired up once in boot() below), and every other listener on it stay
// attached exactly as they were -- there is exactly one set-password
// form and one handler in this file, just three places it can visually
// sit. Idempotent: calling this again with the account (and
// wizardPasswordActive) in the same state just re-parents the node to
// where it already is, which is harmless.
//
// Also suppressed for as long as #account-wizard-dialog is open on ANY
// step, not just its own password step -- Matt's own complaint: this
// banner asking for a password at the top of the page while the wizard
// is mid fork/name/team/join competes with a flow that's already asking
// for the reader's attention. Deliberately does NOT touch the form's
// current location in that earlier-step case (isWizardDialogOpen() true,
// wizardPasswordActive still false) -- the wizard isn't showing it yet
// either, so it just stays wherever it already was; the wizard's own
// password step reparents it itself the moment it actually needs it
// (finishWizard() above). handleWizardDialogClosed() below re-calls this
// once the dialog closes, so the banner (and the form, if it's owed)
// resumes its normal top-of-page job the instant the wizard stops being
// the thing on screen -- whether the dialog closed because the wizard
// finished or because the reader dismissed it early.
function isWizardDialogOpen() {
  const dialog = document.getElementById('account-wizard-dialog');
  return !!(dialog && dialog.open);
}

function renderOwesPasswordBanner(account) {
  const banner = document.getElementById('account-owes-password-banner');
  const slot = document.getElementById('account-owes-password-form-slot');
  const wizardSlot = document.getElementById('account-wizard-password-form-slot');
  const anchor = document.getElementById('account-password-form-anchor');
  const form = document.getElementById('account-password-form');

  if (wizardPasswordActive && account.owes_password) {
    banner.hidden = true;
    wizardSlot.appendChild(form);
    return;
  }

  if (isWizardDialogOpen()) {
    banner.hidden = true;
    return;
  }

  banner.hidden = !account.owes_password;
  if (account.owes_password) {
    slot.appendChild(form);
  } else {
    anchor.insertAdjacentElement('afterend', form);
  }
}

async function handlePasswordSubmit(e) {
  e.preventDefault();
  clearPasswordMessages();

  const newPasswordInput = document.getElementById('f-account-new-password');
  const currentPasswordInput = document.getElementById('f-account-current-password');
  const newPassword = newPasswordInput.value;
  if (!newPassword) {
    showPasswordError('Enter a password.');
    newPasswordInput.focus();
    return;
  }

  const body = { new_password: newPassword };
  const currentField = document.getElementById('account-password-current-field');
  if (!currentField.hidden) {
    if (!currentPasswordInput.value) {
      showPasswordError('Enter your current password.');
      currentPasswordInput.focus();
      return;
    }
    body.current_password = currentPasswordInput.value;
  }

  const submitBtn = document.getElementById('account-password-submit');
  submitBtn.disabled = true;
  try {
    const res = await fetch('/api/account/password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      showPasswordError((data && data.error) || 'Something went wrong. Try again in a moment.');
      return;
    }
    newPasswordInput.value = '';
    currentPasswordInput.value = '';
    const successEl = passwordSuccessEl();
    successEl.textContent = 'Password saved.';
    successEl.hidden = false;
    await refreshAccountCore();
    // If this submit was the wizard's own password step (finishWizard()
    // put us here because owes_password was true right after joining/
    // adopting), that's the last thing the wizard was waiting on --
    // close it now. refreshAccountCore() just re-read owes_password as
    // false and already re-parented #account-password-form back to its
    // normal Security-panel home via renderOwesPasswordBanner() above;
    // completeWizard() below is what flips the Player panel over to its
    // ordinary "linked" summary. A no-op for every OTHER caller of this
    // form (the top banner, the plain Security panel edit) --
    // wizardPasswordActive is only ever true while the wizard step is
    // showing it.
    if (wizardPasswordActive) completeWizard();
  } catch (err) {
    showPasswordError('Could not reach the server. Check your connection and try again.');
  } finally {
    submitBtn.disabled = false;
  }
}

async function handlePasswordRemove() {
  clearPasswordMessages();
  const btn = document.getElementById('account-password-remove-btn');
  btn.disabled = true;
  try {
    const res = await fetch('/api/account/password', { method: 'DELETE' });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      showPasswordError((data && data.error) || 'Something went wrong. Try again in a moment.');
      return;
    }
    const successEl = passwordSuccessEl();
    successEl.textContent = data.warning_last_door
      ? 'Password removed. This account now has only one way to sign in.'
      : 'Password removed.';
    successEl.hidden = false;
    await refreshAccountCore();
  } catch (err) {
    showPasswordError('Could not reach the server. Check your connection and try again.');
  } finally {
    btn.disabled = false;
  }
}

// ============================================================================
// SECURITY: two-factor authentication (app/totp_api.py's enroll/
// activate/disable routes)
// ============================================================================

function showTotpError(message) {
  const el = document.getElementById('account-totp-error');
  el.textContent = message;
  el.hidden = false;
}

function showTotpSuccess(message) {
  const el = document.getElementById('account-totp-success');
  el.textContent = message;
  el.hidden = false;
}

function clearTotpMessages() {
  document.getElementById('account-totp-error').hidden = true;
  document.getElementById('account-totp-success').hidden = true;
}

// Hides every one of this panel's mutually-exclusive sub-views before
// showing exactly one -- same "one function decides the whole panel's
// shape" discipline renderPasswordSection() already follows, so a
// caller never has to remember which OTHER divs a given state leaves
// behind.
function _hideAllTotpViews() {
  document.getElementById('account-totp-unavailable').hidden = true;
  document.getElementById('account-totp-off').hidden = true;
  document.getElementById('account-totp-enroll').hidden = true;
  document.getElementById('account-totp-recovery-reveal').hidden = true;
  document.getElementById('account-totp-on').hidden = true;
}

// Reflects GET /api/account's own `totp` field (app/account_api.py's
// _totp_out()): {enabled, available, recovery_codes_remaining}.
// Deliberately does NOT try to reconstruct an in-progress enrollment
// across a page reload -- a still-PENDING secret (enroll called, code
// never confirmed) has no representation in this response at all (see
// that helper's own docstring: `enabled` only ever reflects an
// ACTIVATED secret), so a reload mid-enrollment simply lands back on
// the "off" view; clicking "Enable" again starts a fresh enrollment,
// which server-side silently replaces whatever unproven secret was
// already pending (POST /api/account/totp/enroll's own docstring) --
// there is nothing lost that was ever actually usable.
function renderTotpSection(account) {
  const totp = account.totp || { enabled: false, available: false, recovery_codes_remaining: null };
  _hideAllTotpViews();

  if (!totp.available) {
    document.getElementById('account-totp-unavailable').hidden = false;
    return;
  }

  if (totp.enabled) {
    document.getElementById('account-totp-on').hidden = false;
    const remainingEl = document.getElementById('account-totp-recovery-remaining');
    const n = totp.recovery_codes_remaining;
    remainingEl.textContent = (typeof n === 'number')
      ? `${n} recovery code${n === 1 ? '' : 's'} remaining.`
      : '';
    // Collapse any confirm form left open from a previous render.
    document.getElementById('account-totp-disable-confirm').hidden = true;
  } else {
    document.getElementById('account-totp-off').hidden = false;
  }
}

async function handleTotpEnableClick() {
  clearTotpMessages();
  const btn = document.getElementById('account-totp-enable-btn');
  btn.disabled = true;
  try {
    const res = await fetch('/api/account/totp/enroll', { method: 'POST' });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      showTotpError((data && data.error) || 'Something went wrong. Try again in a moment.');
      return;
    }

    _hideAllTotpViews();
    document.getElementById('account-totp-enroll').hidden = false;
    // SECURITY: the QR markup here is app/totp_api.py's own
    // _render_qr_svg() output -- a plain SVG this server rendered from
    // the otpauth:// URI it just generated, never anything supplied by
    // a browser or another user (unlike, say, a chat message or a
    // profile field). innerHTML is the right tool for inserting a real
    // <svg> element as markup (as opposed to text) -- the same
    // reasoning frontend/signin-email.js's own PROVIDER_ICONS insertion
    // already applies to its own trusted, this-app-authored SVG
    // strings.
    document.getElementById('account-totp-qr').innerHTML = data.qr_svg;
    document.getElementById('account-totp-secret-text').textContent = data.secret;
    document.getElementById('f-account-totp-activate-code').value = '';
    document.getElementById('f-account-totp-activate-code').focus();
  } catch (err) {
    showTotpError('Could not reach the server. Check your connection and try again.');
  } finally {
    btn.disabled = false;
  }
}

function handleTotpEnrollCancel() {
  clearTotpMessages();
  _hideAllTotpViews();
  document.getElementById('account-totp-off').hidden = false;
}

async function handleTotpActivateSubmit(e) {
  e.preventDefault();
  clearTotpMessages();
  const input = document.getElementById('f-account-totp-activate-code');
  const code = (input.value || '').trim();
  if (!/^[0-9]{6}$/.test(code)) {
    showTotpError('Enter the 6-digit code from your authenticator app.');
    return;
  }

  const submitBtn = document.getElementById('account-totp-activate-submit');
  submitBtn.disabled = true;
  try {
    const res = await fetch('/api/account/totp/activate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code }),
    });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      showTotpError((data && data.error) || 'That code was not accepted. Check it and try again.');
      return;
    }

    _hideAllTotpViews();
    document.getElementById('account-totp-recovery-reveal').hidden = false;
    const list = document.getElementById('account-totp-recovery-codes');
    list.replaceChildren();
    (data.recovery_codes || []).forEach((code) => {
      const li = document.createElement('li');
      li.textContent = code;
      list.appendChild(li);
    });
  } catch (err) {
    showTotpError('Could not reach the server. Check your connection and try again.');
  } finally {
    submitBtn.disabled = false;
  }
}

async function handleTotpRecoveryAck() {
  showTotpSuccess('Two-factor authentication is enabled.');
  await refreshAccountCore();
}

function handleTotpDisableClick() {
  clearTotpMessages();
  document.getElementById('account-totp-disable-confirm').hidden = false;
  document.getElementById('f-account-totp-disable-code').value = '';
  document.getElementById('f-account-totp-disable-code').focus();
}

function handleTotpDisableCancel() {
  document.getElementById('account-totp-disable-confirm').hidden = true;
}

async function handleTotpDisableSubmit(e) {
  e.preventDefault();
  clearTotpMessages();
  const input = document.getElementById('f-account-totp-disable-code');
  const value = (input.value || '').trim();
  if (!value) {
    showTotpError('Enter a code or one of your recovery codes.');
    return;
  }
  // A live TOTP code is always exactly 6 digits (app/totp.py's own
  // _DIGITS); anything else is treated as a recovery code -- the same
  // "shape tells you which one" split app/totp_api.py's DELETE
  // /api/account/totp accepts either field for, just decided
  // client-side here so this form only needs one input.
  const body = /^[0-9]{6}$/.test(value) ? { code: value } : { recovery_code: value };

  const submitBtn = document.getElementById('account-totp-disable-submit');
  submitBtn.disabled = true;
  try {
    const res = await fetch('/api/account/totp', {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      showTotpError((data && data.error) || 'That code was not accepted. Check it and try again.');
      return;
    }
    document.getElementById('account-totp-disable-confirm').hidden = true;
    showTotpSuccess('Two-factor authentication has been disabled.');
    await refreshAccountCore();
  } catch (err) {
    showTotpError('Could not reach the server. Check your connection and try again.');
  } finally {
    submitBtn.disabled = false;
  }
}

// ============================================================================
// ADMIN (the top-level rail group, gated on account.role) and, inside
// Security, "Claim a role" (POST /api/admin/roles/claim, the flow that
// mirrors POST /api/account/link-key -- see app/admin_api.py's own
// module docstring for the full design). One function drives both,
// off the one GET /api/account response -- account.role and
// account.totp are read here exactly once, never recomputed anywhere
// else on this page, so there is exactly one source of truth for "does
// this account hold a role, and can it use it yet."
//
// ---- the six states, and what each one says ---------------------------
//
// A real person hit this today: granted admin, with no two-factor set
// up yet, this section used to stack FOUR sentences -- "holds admin,"
// "enable two-factor before opening the panel," "already holds admin,
// entering a token elevates it," "enable two-factor before claiming" --
// two pairs saying the same two things twice, because the has-a-role
// copy and the claim-form copy were written assuming a reader only
// ever saw one or the other, and then both started rendering together.
// He read all four and still sent the person an API key instead of
// telling them to turn on two-factor. Every state below says each true
// thing exactly once:
//
//   no role,      no two-factor:  one sentence -- what unlocks claiming
//                                  (turn on two-factor), folded into the
//                                  same sentence that explains the claim
//                                  itself. No form (nothing to submit
//                                  yet).
//   no role,      two-factor on:  one short sentence + the claim form.
//   holds admin,  no two-factor:  role line, then the ONE gate sentence
//                                  (covers both opening the panel and
//                                  elevating), then -- separated by a
//                                  divider, in the smallest text on the
//                                  page -- a single subordinate mention
//                                  that elevating to operator becomes
//                                  possible once that gate clears. No
//                                  form yet; nothing to submit.
//   holds admin,  two-factor on:  role line + the panel link, then the
//                                  same divider-separated subordinate
//                                  mention, now with the actual form.
//   holds operator, no two-factor: role line + the one gate sentence.
//                                  Nothing about elevating -- operator
//                                  has nothing above it to claim.
//   holds operator, two-factor on: role line + the panel link. Nothing
//                                  else.
//
// ---- where each state's copy lives -------------------------------------
//
// The panel-link gate sentence (#account-admin-has-role-needs-totp) is
// the one Matt specifically flagged as needing to stay prominent -- see
// this file's own comment on #account-admin-group in account.html.
// #account-admin-claim-block (hint + error/success + form) is the one
// movable piece: it lives in Security's "Claim a role" panel by default
// and gets physically relocated into the Admin group's own
// #account-admin-elevate-anchor instead whenever the account already
// holds admin -- same appendChild-relocation account.js already uses
// to move #account-password-form between the owes-password banner and
// its normal Security home (see that form's own comment in
// account.html). Relocating rather than duplicating the block means
// there is exactly one hint paragraph, one error/success pair, and one
// submit handler for "claim or elevate to operator," never two copies
// that could say different things.
// ============================================================================

const ADMIN_ROLE_LABELS = { admin: 'admin', operator: 'operator' };

function renderAdminSection(account) {
  const groupEl = document.getElementById('account-admin-group');
  const roleLineEl = document.getElementById('account-admin-role-line');
  const needsTotpEl = document.getElementById('account-admin-has-role-needs-totp');
  const panelLinkEl = document.getElementById('account-admin-panel-link');
  const elevateEl = document.getElementById('account-admin-elevate');
  const elevateAnchorEl = document.getElementById('account-admin-elevate-anchor');
  const claimPanelEl = document.getElementById('account-admin-claim-panel');
  const claimAnchorEl = document.getElementById('account-admin-claim-anchor');
  const claimBlockEl = document.getElementById('account-admin-claim-block');
  const claimHintEl = document.getElementById('account-admin-claim-hint');
  const claimFormEl = document.getElementById('account-admin-claim-form');

  const totpOn = !!(account.totp && account.totp.enabled);
  const role = account.role || null;

  // The rail-visible group: hidden outright for no role, so
  // buildAccountToc() never lists "Admin" for an account that has
  // nothing to do there. Both admin and operator get it -- gated on
  // "holds any role," never on which one.
  groupEl.hidden = !role;
  // Security's claim panel is the mirror image: visible only for no
  // role. An admin's elevate path lives in the group above instead
  // (see #account-admin-elevate below), so once any role is held this
  // panel has nothing left to show.
  claimPanelEl.hidden = !!role;

  // Default parking spot for the one movable claim/elevate block --
  // its own markup's "normal home" (account.html). Every state except
  // admin leaves it right here (for no role, because this is where it's
  // actually shown; for operator, because there is nothing for it to do
  // in either spot, and this is the one that's already hidden via
  // #account-admin-claim-panel above). The admin branch below moves it
  // out. Unconditional, before any early return, so it can never be
  // left sitting outside both hidden ancestors.
  claimAnchorEl.appendChild(claimBlockEl);

  if (!role) {
    if (totpOn) {
      claimHintEl.textContent = 'Claim the operator role with the admin token given to you out of band.';
      claimFormEl.hidden = false;
    } else {
      // One sentence carries both the claim description and the gate --
      // there is no form yet to separately warn about, so there is
      // nothing a second sentence would add.
      claimHintEl.textContent = 'Claim the operator role with an admin token given to you out of band, once two-factor authentication above is active — the highest-privilege role in this app never sits on a single factor.';
      claimFormEl.hidden = true;
    }
    document.getElementById('account-admin-claim-submit').disabled = !totpOn;
    return;
  }

  roleLineEl.textContent =
    'This account holds the ' + (ADMIN_ROLE_LABELS[role] || role) + ' role.';

  // Holding a role is not enough to USE it -- app/admin_api.py's
  // _role_guard() also requires active two-factor authentication on
  // the account, for admin and operator alike (enforced at USE, not at
  // grant -- an operator can hand out the role before someone has
  // enrolled an authenticator). Stated exactly once here, covering both
  // the panel link right below it and, for an admin, the elevate form
  // further down -- see this function's own header comment for why
  // that "exactly once" matters.
  needsTotpEl.hidden = totpOn;
  panelLinkEl.hidden = !totpOn;

  if (role !== 'admin') {
    // operator: there is nothing above it to claim, so the elevate
    // block -- divider, hint and form alike -- stays hidden entirely,
    // and the movable claim block is left parked in its Security home
    // (harmless: that panel is hidden too, for any role).
    elevateEl.hidden = true;
    document.getElementById('account-admin-claim-submit').disabled = !totpOn;
    return;
  }

  // admin: app/admin_api.py's POST /api/admin/roles/claim deliberately
  // lets an account that already holds admin claim operator the same
  // way any other account does (see that route's own docstring). Shown
  // as a clearly secondary action below the panel link -- a divider
  // plus the page's smallest text style, never its own heading or box
  // -- so it reads as one small extra thing tucked under "Open the
  // admin panel," not a second instruction competing for the same
  // attention.
  elevateEl.hidden = false;
  elevateAnchorEl.appendChild(claimBlockEl);
  if (totpOn) {
    claimHintEl.textContent = 'This account can also claim the operator role with an admin token issued out of band.';
    claimFormEl.hidden = false;
  } else {
    // The gate itself was already said once, above (needsTotpEl) --
    // this only adds the one new fact: elevating is on the other side
    // of that same gate too.
    claimHintEl.textContent = 'Once two-factor authentication above is active, this account can also claim the operator role with an admin token.';
    claimFormEl.hidden = true;
  }
  document.getElementById('account-admin-claim-submit').disabled = !totpOn;
}

function showAdminClaimError(message) {
  const el = document.getElementById('account-admin-claim-error');
  el.textContent = message;
  el.hidden = false;
}

async function handleAdminClaimSubmit(e) {
  e.preventDefault();
  document.getElementById('account-admin-claim-error').hidden = true;
  document.getElementById('account-admin-claim-success').hidden = true;

  const input = document.getElementById('f-account-admin-token');
  const token = input.value;
  if (!token) {
    showAdminClaimError('Enter the admin token.');
    return;
  }

  const submitBtn = document.getElementById('account-admin-claim-submit');
  submitBtn.disabled = true;
  try {
    const res = await fetch('/api/admin/roles/claim', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token }),
    });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (res.status === 404) {
      showAdminClaimError('Admin access is not configured on this deployment.');
      return;
    }
    if (!res.ok) {
      showAdminClaimError((data && data.error) || 'That token was not accepted. Check it and try again.');
      return;
    }
    input.value = '';
    document.getElementById('account-admin-claim-success').hidden = false;
    document.getElementById('account-admin-claim-success').textContent = 'You now hold the operator role.';
    await refreshAccountCore();
  } catch (err) {
    showAdminClaimError('Could not reach the server. Check your connection and try again.');
  } finally {
    submitBtn.disabled = false;
  }
}

// ============================================================================
// SECURITY: contact email (POST /api/account/contact-email, and the
// one-click POST /api/account/contact-email/use-identity below it)
// ============================================================================

// `identities` (GET /api/account's own identities list, always passed
// alongside contactEmail by every caller below) is what decides whether
// the "Use my verified email" button shows at all -- it is never worth
// offering when nothing on the account has email_verified true, since
// POST /api/account/contact-email/use-identity would just 409. This is
// purely a UI nicety: the backend enforces the same rule itself either
// way, this only saves a person a click that could never succeed.
function renderContactEmail(contactEmail, identities) {
  const current = document.getElementById('account-contact-email-current');
  const useBtn = document.getElementById('account-contact-email-use-identity-btn');
  const hasVerifiedIdentity = Array.isArray(identities) && identities.some((i) => i.email_verified);

  if (!contactEmail) {
    // "No contact email set." used to be the whole story here, but for
    // an account signed in through a verified provider identity that's
    // misleading -- MeshWars already holds a reachable, verified
    // address, it just hasn't been copied onto this separate
    // contact_email column yet (see app/db.py's account.contact_email
    // comment for why that's deliberately its own field, never derived
    // from account_identity automatically). Say so, and offer the
    // one-click fix instead of only the blank manual box.
    current.textContent = hasVerifiedIdentity
      ? 'No contact email saved yet — but this account has a verified sign-in email. Use it below, or enter a different address.'
      : 'No contact email set.';
    if (useBtn) useBtn.hidden = !hasVerifiedIdentity;
    return;
  }

  if (useBtn) useBtn.hidden = true;
  current.textContent = contactEmail.verified
    ? `${contactEmail.email} — verified.`
    : `${contactEmail.email} — not verified yet. Check your inbox for the verification link, or save again to resend it.`;
}

function showContactEmailError(message) {
  const el = document.getElementById('account-contact-email-error');
  el.textContent = message;
  el.hidden = false;
}

async function handleContactEmailSubmit(e) {
  e.preventDefault();
  const el = document.getElementById('account-contact-email-error');
  el.hidden = true;

  const input = document.getElementById('f-account-contact-email');
  const email = input.value.trim();
  if (!email) {
    showContactEmailError('Enter an email address.');
    return;
  }

  const submitBtn = document.getElementById('account-contact-email-submit');
  submitBtn.disabled = true;
  try {
    const res = await fetch('/api/account/contact-email', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email }),
    });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (res.status === 404) {
      showContactEmailError('Email isn’t configured on this deployment, so a contact address can’t be verified.');
      return;
    }
    if (!res.ok) {
      showContactEmailError((data && data.error) || 'Something went wrong. Try again in a moment.');
      return;
    }
    input.value = '';
    setLastAccountContactEmail({ email: data.email, verified: data.verified });
  } catch (err) {
    showContactEmailError('Could not reach the server. Check your connection and try again.');
  } finally {
    submitBtn.disabled = false;
  }
}

// Records the outcome of either contact-email route into lastAccountData
// (so the identities list stays alongside it for renderContactEmail's
// own hasVerifiedIdentity check) and re-renders from that single copy,
// rather than each handler re-deriving what to pass -- both
// handleContactEmailSubmit and handleUseIdentityEmailClick funnel their
// success response through here.
function setLastAccountContactEmail(contactEmail) {
  if (lastAccountData) {
    lastAccountData = Object.assign({}, lastAccountData, { contact_email: contactEmail });
  }
  renderContactEmail(contactEmail, lastAccountData ? lastAccountData.identities : []);
}

// One click, no form: POST /api/account/contact-email/use-identity
// takes no body at all (see that route's own docstring for why -- the
// address is chosen server-side from the account's own verified
// identity, never something this page supplies), so there is nothing
// to validate here beyond disabling the button while the request is in
// flight.
async function handleUseIdentityEmailClick() {
  const el = document.getElementById('account-contact-email-error');
  el.hidden = true;

  const btn = document.getElementById('account-contact-email-use-identity-btn');
  btn.disabled = true;
  try {
    const res = await fetch('/api/account/contact-email/use-identity', { method: 'POST' });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      showContactEmailError((data && data.error) || 'Something went wrong. Try again in a moment.');
      return;
    }
    setLastAccountContactEmail({ email: data.email, verified: data.verified });
  } catch (err) {
    showContactEmailError('Could not reach the server. Check your connection and try again.');
  } finally {
    btn.disabled = false;
  }
}

// ============================================================================
// SECURITY: API key rotation (POST /api/account/rotate-key)
// ============================================================================

function showRotateKeyError(message) {
  const el = document.getElementById('account-rotate-key-error');
  el.textContent = message;
  el.hidden = false;
}

function handleRotateKeyBtnClick() {
  document.getElementById('account-rotate-key-error').hidden = true;
  document.getElementById('account-rotate-key-confirm').hidden = false;
}

function handleRotateKeyCancel() {
  document.getElementById('account-rotate-key-confirm').hidden = true;
}

async function handleRotateKeyConfirm() {
  const errEl = document.getElementById('account-rotate-key-error');
  errEl.hidden = true;
  const confirmBtn = document.getElementById('account-rotate-key-confirm-btn');
  confirmBtn.disabled = true;
  // Captured BEFORE the request -- whether there was actually an old
  // key to retire decides which warning below is true. Falls back to
  // "yes, there was one" (the safer, stricter wording) if lastAccountData
  // hasn't been populated yet for some reason, rather than assuming the
  // gentler first-key wording without evidence.
  const hadKeyBefore = !lastAccountData || !lastAccountData.player || lastAccountData.player.has_api_key !== false;
  try {
    const res = await fetch('/api/account/rotate-key', { method: 'POST' });
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    if (!res.ok) {
      showRotateKeyError((data && data.error) || 'Something went wrong. Try again in a moment.');
      return;
    }
    document.getElementById('account-rotate-key-confirm').hidden = true;
    const resultEl = document.getElementById('account-rotate-key-result');
    resultEl.replaceChildren();

    const warning = document.createElement('div');
    warning.className = 'account-warning-box account-warning-box-strong';
    const strong = document.createElement('strong');
    strong.textContent = 'Copy this key now — this is the only time it will ever be shown.';
    warning.appendChild(strong);
    warning.appendChild(document.createTextNode(hadKeyBefore
      ? (' Closing or reloading this page loses it for good. MeshWars stores only a one-way hash of your key, '
        + 'never the key itself, so there is no way for anyone, including an admin, to look it back up. The only '
        + 'fix for a lost key is another rotation, which retires this one too. Your old key stopped working the '
        + 'instant this one was issued — paste this into MeshMapper’s Settings, then API Endpoints, then API '
        + 'Key, before you do anything else.')
      : (' Closing or reloading this page loses it for good. MeshWars stores only a one-way hash of your key, '
        + 'never the key itself, so there is no way for anyone, including an admin, to look it back up. If you '
        + 'lose it, generating a new one is the only fix.')));
    resultEl.appendChild(warning);
    resultEl.appendChild(buildCopyRow(data.key));
    resultEl.hidden = false;

    // Now has a live key regardless of whether it did before -- keep
    // lastAccountData and the panel wording above the result box (still
    // on screen) in sync, same as handleTeamSwitchConfirm() above does
    // for a team change.
    if (lastAccountData && lastAccountData.player) {
      lastAccountData = Object.assign({}, lastAccountData, {
        player: Object.assign({}, lastAccountData.player, { has_api_key: true }),
      });
    }
    renderKeyPanel(true);
  } catch (err) {
    showRotateKeyError('Could not reach the server. Check your connection and try again.');
  } finally {
    confirmBtn.disabled = false;
  }
}

// ============================================================================
// SECURITY: account deletion (DELETE /api/account)
//
// See app/account_api.py's DELETE /api/account docstring for the full
// contract -- summarized here only enough to explain why this reads
// lastAccountData rather than asking the server anything extra: the
// confirmation field is the caller's OWN player's display_name, exact
// case-sensitive match, EXCEPT for the one account shape with no
// player to name at all (a fixed literal phrase, DELETE_ACCOUNT_NO_
// PLAYER_PHRASE below), and the one extra credential the route demands
// is whichever of TOTP/password this specific account actually holds
// -- never both, never a placeholder for the one it lacks.
// lastAccountData.totp.enabled and .has_password (GET /api/account)
// are the same two fields renderTotpSection()/renderPasswordSection()
// already trust for the identical question, reused here rather than a
// second GET /api/account round trip just to ask again.
// ============================================================================

// The one literal DELETE /api/account accepts from an account with no
// linked player -- see that route's own _NO_PLAYER_CONFIRM_PHRASE.
// Duplicated here as a constant rather than fetched, same as every
// other server-side literal this page already has to display exactly
// (e.g. the six-digit TOTP shape check just below): it never changes
// without both sides of this contract changing together.
const DELETE_ACCOUNT_NO_PLAYER_PHRASE = 'DELETE MY ACCOUNT';

function showDeleteAccountError(message) {
  const el = document.getElementById('account-delete-error');
  el.textContent = message;
  el.hidden = false;
}

// Opens the confirm block and picks which extra credential field (if
// any) to show, fresh, every time -- never trusts whatever was left
// visible from a previous open, since TOTP/password state can change
// underneath this panel without a reload (turning TOTP on above, for
// instance).
function handleDeleteAccountBtnClick() {
  document.getElementById('account-delete-error').hidden = true;

  const player = lastAccountData && lastAccountData.player;
  const nameLabel = document.getElementById('account-delete-name-label');
  const nameInput = document.getElementById('f-account-delete-name');
  nameInput.value = '';
  // player.display_name is player-supplied -- textContent, not
  // innerHTML, same discipline map2.js's own comment on this exact
  // point already documents.
  nameLabel.textContent = player
    ? `Type your display name — ${player.display_name} — to confirm`
    : `Type ${DELETE_ACCOUNT_NO_PLAYER_PHRASE} to confirm`;

  const totpActive = !!(lastAccountData && lastAccountData.totp && lastAccountData.totp.enabled);
  const hasPassword = !!(lastAccountData && lastAccountData.has_password);

  const totpField = document.getElementById('account-delete-totp-field');
  document.getElementById('f-account-delete-totp').value = '';
  totpField.hidden = !totpActive;

  const passwordField = document.getElementById('account-delete-password-field');
  document.getElementById('f-account-delete-password').value = '';
  // Only ever asked for when TOTP is NOT active -- DELETE /api/account
  // checks TOTP first, ahead of password, exactly once, so this mirrors
  // that same either/or rather than ever showing both fields at once.
  passwordField.hidden = totpActive || !hasPassword;

  document.getElementById('account-delete-confirm').hidden = false;
  nameInput.focus();
}

function handleDeleteAccountCancel() {
  document.getElementById('account-delete-confirm').hidden = true;
}

async function handleDeleteAccountSubmit(e) {
  e.preventDefault();
  const errEl = document.getElementById('account-delete-error');
  errEl.hidden = true;

  const player = lastAccountData && lastAccountData.player;
  const totpActive = !!(lastAccountData && lastAccountData.totp && lastAccountData.totp.enabled);
  const hasPassword = !!(lastAccountData && lastAccountData.has_password);

  // Sent EXACTLY as typed -- the route's own comparison is
  // case-sensitive with no trimming (see its docstring), so trimming
  // here would only let a whitespace typo pass a client-side check it
  // would still fail server-side.
  const nameValue = document.getElementById('f-account-delete-name').value;
  if (!nameValue) {
    showDeleteAccountError(player
      ? 'Type your display name to confirm.'
      : `Type ${DELETE_ACCOUNT_NO_PLAYER_PHRASE} to confirm.`);
    return;
  }
  const body = { display_name: nameValue };

  if (totpActive) {
    const code = document.getElementById('f-account-delete-totp').value.trim();
    if (!code) {
      showDeleteAccountError('Enter a current two-factor code or one of your recovery codes.');
      return;
    }
    // Same "shape tells you which one" split handleTotpDisableSubmit()
    // above already uses for the identical DELETE /api/account/totp
    // choice -- a live code is always exactly 6 digits (app/totp.py's
    // own _DIGITS), anything else is treated as a recovery code.
    if (/^[0-9]{6}$/.test(code)) {
      body.totp_code = code;
    } else {
      body.totp_recovery_code = code;
    }
  } else if (hasPassword) {
    const password = document.getElementById('f-account-delete-password').value;
    if (!password) {
      showDeleteAccountError('Enter your current password.');
      return;
    }
    body.password = password;
  }

  const submitBtn = document.getElementById('account-delete-submit');
  submitBtn.disabled = true;
  try {
    const res = await fetch('/api/account', {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (res.ok) {
      // The response already cleared the session cookie server-side
      // (app/account_api.py's delete_account() calls
      // clear_session_cookie() before returning) -- a full navigation,
      // not a fetch-and-rerender, specifically so nothing on this page
      // tries another authenticated call against a session that no
      // longer exists. Lands back on this same page's own signed-out
      // view, with the banner #account-deleted-banner shows -- see
      // that element's own comment in account.html.
      window.location.assign('/account?deleted=1');
      return;
    }
    let data = null;
    try { data = await res.json(); } catch (err) { data = null; }
    const serverError = data && data.error;
    let message;
    if (res.status === 409) {
      // Both of DELETE /api/account's two possible 409s (wrong display
      // name; wrong/missing literal phrase for a no-player account)
      // are already worded to read correctly on their own -- see that
      // route's own docstring for why a mismatch gets no more detail
      // than that.
      message = serverError || 'That did not match. Check it and try again.';
    } else if (res.status === 401) {
      message = serverError || 'That code or password was not accepted. Check it and try again.';
    } else if (res.status === 400) {
      message = serverError || 'Something is missing from this request. Check the form and try again.';
    } else {
      message = serverError || 'Something went wrong. Try again in a moment.';
    }
    showDeleteAccountError(message);
  } catch (err) {
    showDeleteAccountError('Could not reach the server. Check your connection and try again.');
  } finally {
    submitBtn.disabled = false;
  }
}

// Reads DELETE /api/account's own redirect-with-a-query-param landing
// (see handleDeleteAccountSubmit() above and #account-deleted-banner's
// comment in account.html) -- same shape signin-email.js's own
// showAuthErrorFromQuery() already establishes for a failed sign-in
// redirect, just success-toned and local to this page since account.js
// is the only script that ever sets this particular query param.
function showAccountDeletedBanner() {
  const el = document.getElementById('account-deleted-banner');
  if (!el) return;
  if (new URLSearchParams(window.location.search).get('deleted') !== '1') return;
  el.textContent = 'Your account has been deleted.';
  el.hidden = false;
}

// ============================================================================
// Load every player-scoped section -- called once a linked player is
// confirmed (loadAccount() on boot, or right after a successful
// connect-by-key). Each of these is independent and fails quietly on
// its own (see each load* function above) so one slow or broken
// section never blocks the rest of the page from populating.
// ============================================================================

function loadPlayerSections() {
  // Each of the six is already independent and already fails quietly
  // on its own (see the comment above) -- Promise.all here doesn't
  // change any of that, it only gives refreshAccountNav() below a
  // single moment to wait for: once every one of them has either
  // rendered or given up, re-scan the DOM for search. Without this,
  // the search index built right after applyPlayerGate() (see that
  // function's own comment) would only ever see these panels' static
  // hint text -- none of the radios list, stats, team, check-ins or
  // honors this call is about to fill in, because those fetches are
  // still in flight at that point. .catch() covers the case where one
  // of the six actually throws instead of failing quietly, so a
  // rejected promise there can't stop this from ever re-scanning.
  Promise.all([
    loadRadios(),
    loadCheckinConfirmStatus(),
    loadStats(),
    loadTeamStatus(),
    loadCheckins(),
    loadHonors(),
  ]).catch(() => {}).then(refreshAccountNav);
}

// ---- Completing a pending link (GET /api/account/pending + POST
// /api/account/pending/link) ------------------------------------------
//
// The other half of frontend/link.js's "sign in with a method you
// already use" choice: that choice sends the browser through a FULL,
// separate OAuth round trip for a different provider, which -- if it
// resolves as a login (case 1) or auto-link (case 3) -- lands back
// here, signed in, with the ORIGINAL pending identity's cookie
// (mw_pending_token) still sitting untouched in the browser (an
// unrelated provider's callback never clears it -- see
// app/oauth_api.py's _clear_flow_cookies docstring, which only ever
// touches the flow cookies, not this one). So every load of this page,
// once a session is confirmed, checks for a leftover pending identity
// and -- if one is there -- redeems it onto the account that just
// signed in, then says so.
async function maybeCompletePendingLink() {
  let pending = null;
  try {
    const res = await fetch('/api/account/pending');
    if (res.ok) pending = await res.json();
  } catch (err) {
    pending = null;
  }
  if (!pending) return;

  try {
    const res = await fetch('/api/account/pending/link', { method: 'POST' });
    if (!res.ok) return; // e.g. already linked elsewhere -- say nothing, not an error the visitor caused
    const banner = document.getElementById('account-linked-banner');
    banner.textContent = `Connected: ${pending.provider_label || pending.provider} is now signed in to this account.`;
    banner.hidden = false;
  } catch (err) {
    // Offline -- leave it for the next page load to try again.
  }
}

// Re-fetches GET /api/account and re-renders every section it alone
// drives (identities, password eligibility, contact email, sessions) --
// called after any Security-panel mutation (identity unlink, password
// set/remove) so those panels can never drift from what the server
// actually holds. Deliberately does NOT touch player/team/stats/etc.:
// none of those can be affected by a Security-panel action.
async function refreshAccountCore() {
  try {
    const res = await fetch('/api/account');
    if (!res.ok) return;
    const data = await res.json();
    lastAccountData = data;
    renderIdentities(data.identities);
    await renderAddIdentityProviders(data.identities);
    renderSessions(data.sessions);
    renderPasswordSection(data);
    renderOwesPasswordBanner(data);
    renderTotpSection(data);
    renderAdminSection(data);
    renderContactEmail(data.contact_email, data.identities);
    // None of the six re-renders above ever add or remove a whole
    // panel -- Security's own headings never change shape here -- but
    // several of them (identities, sessions) do change the TEXT search
    // reads back out of the DOM, so the index is worth refreshing even
    // though the rail itself never needs to be.
    refreshAccountNav();
  } catch (err) {
    // Leave whatever was already rendered in place.
  }
}

// ---- boot -------------------------------------------------------------

// True once if frontend/add-community.js asked, in the last 30 minutes,
// for the visitor to be sent back to it.
function takeAddCommunityReturn() {
  try {
    const at = Number(localStorage.getItem('mwReturnToAddCommunity'));
    localStorage.removeItem('mwReturnToAddCommunity');
    return at > 0 && Date.now() - at < 30 * 60 * 1000;
  } catch (err) {
    return false;
  }
}

async function loadAccount() {
  const loadingEl = document.getElementById('account-loading');
  let res;
  try {
    res = await fetch('/api/account');
  } catch (err) {
    loadingEl.hidden = true;
    renderSignedOut();
    return;
  }

  loadingEl.hidden = true;

  if (!res.ok) {
    renderSignedOut();
    return;
  }

  const data = await res.json();
  document.getElementById('account-content').hidden = false;

  await maybeCompletePendingLink();

  // Re-fetch after a possible link above -- the identities list is the
  // one thing that can change out from under the response already in
  // hand. Player/sessions cannot be affected by linking a new sign-in
  // method, so this is not repeated for those.
  let finalData = data;
  try {
    const res2 = await fetch('/api/account');
    if (res2.ok) finalData = await res2.json();
  } catch (err) {
    // Keep the original response.
  }

  // Sent here to sign in (or join) from /add-community: go back once
  // there is a player. The destination is fixed, never read from storage.
  if (finalData.player && takeAddCommunityReturn()) {
    window.location.replace('/add-community');
    return;
  }

  lastAccountData = finalData;
  renderIdentities(finalData.identities);
  await renderAddIdentityProviders(finalData.identities);
  renderPlayer(finalData.player);
  renderSessions(finalData.sessions);
  renderPasswordSection(finalData);
  renderOwesPasswordBanner(finalData);
  renderTotpSection(finalData);
  renderAdminSection(finalData);
  renderContactEmail(finalData.contact_email, finalData.identities);

  // Both read off this SAME load's account_id/query-string -- see
  // showAuthErrorFromQuery()'s own docstring (signin-email.js) and
  // checkProviderLinkOutcome()'s own comment above for the two
  // failure/edge cases a signed-in "connect another provider" attempt
  // can come back as. Run after renderIdentities() above, which starts
  // every render by hiding #account-identities-error -- calling either
  // of these first would just have that hide wipe them out again.
  showAuthErrorFromQuery(document.getElementById('account-identities-error'));
  checkProviderLinkOutcome(finalData.account_id);

  const hasPlayer = !!finalData.player;
  applyPlayerGate(hasPlayer);
  if (hasPlayer) loadPlayerSections();
  // Opens the sign-up wizard automatically the instant this page learns
  // there's no player to link -- the reader never has to find and click
  // the route-back button (#account-wizard-open-btn) on a completely
  // fresh account. Only fires here, once, at boot: nothing else on this
  // page can turn a linked player back into an unlinked one, so there's
  // no later point where this would need to fire again.
  if (!hasPlayer) openWizardDialog(null);
}

function boot() {
  // Runs unconditionally, before we even know whether GET /api/account
  // will say signed-in or signed-out below (loadAccount(), at the
  // bottom of this function) -- a plain query-string read has nothing
  // to wait on, and #account-signin-error only becomes visible at all
  // once #account-signed-out itself does, which is exactly the state a
  // failed sign-in redirect always lands in. See signin-email.js's own
  // showAuthErrorFromQuery() docstring for the message table.
  showAuthErrorFromQuery(document.getElementById('account-signin-error'));
  // Same "nothing to wait on" reasoning as the call just above -- a
  // just-completed DELETE /api/account also lands right back on this
  // same signed-out view. See showAccountDeletedBanner()'s own comment.
  showAccountDeletedBanner();

  document.getElementById('account-connect-form').addEventListener('submit', handleConnectSubmit);
  buildJoinTeamPicker();
  document.getElementById('account-join-form').addEventListener('submit', handleJoinSubmit);
  document.getElementById('account-wizard-open-btn').addEventListener('click', handleWizardOpenBtnClick);
  document.getElementById('account-wizard-dialog-close-btn').addEventListener('click', handleWizardDialogCloseBtnClick);
  document.getElementById('account-wizard-dialog').addEventListener('close', handleWizardDialogClosed);
  document.getElementById('account-wizard-fork-key-btn').addEventListener('click', handleWizardForkKey);
  document.getElementById('account-wizard-fork-new-btn').addEventListener('click', handleWizardForkNew);
  document.getElementById('account-wizard-key-back-btn').addEventListener('click', handleWizardKeyBack);
  document.getElementById('account-wizard-key-done-continue-btn').addEventListener('click', handleWizardKeyDoneContinue);
  document.getElementById('account-wizard-name-back-btn').addEventListener('click', handleWizardNameBack);
  document.getElementById('account-wizard-name-continue-btn').addEventListener('click', handleWizardNameContinue);
  document.getElementById('account-wizard-team-back-btn').addEventListener('click', handleWizardTeamBack);
  document.getElementById('account-wizard-team-continue-btn').addEventListener('click', handleWizardTeamContinue);
  document.getElementById('account-wizard-join-back-btn').addEventListener('click', handleWizardJoinBack);
  document.getElementById('account-wizard-done-continue-btn').addEventListener('click', handleWizardDoneContinue);
  document.getElementById('account-logout-btn').addEventListener('click', handleLogout);
  document.getElementById('account-logout-all-btn').addEventListener('click', handleLogoutAll);
  setupEmailSignInForm(document.getElementById('account-signin-email-form'), {
    input: document.getElementById('f-account-signin-email'),
    errorEl: document.getElementById('account-signin-email-error'),
    sentEl: document.getElementById('account-signin-email-sent'),
    submitBtn: document.getElementById('account-signin-magic-link-btn'),
  });
  setupPasswordSignInForm(document.getElementById('account-signin-email-form'), {
    emailInput: document.getElementById('f-account-signin-email'),
    passwordInput: document.getElementById('f-account-signin-password'),
    errorEl: document.getElementById('account-signin-email-error'),
    submitBtn: document.getElementById('account-signin-password-btn'),
  });
  setupAddIdentityProviderTracking();

  setupAddRadioProtocolToggle();
  document.getElementById('account-add-radio-form').addEventListener('submit', handleAddRadioSubmit);
  document.getElementById('account-status-check-btn').addEventListener('click', handleStatusCheck);
  document.getElementById('account-checkin-health-btn').addEventListener('click', handleCheckinHealthCheck);
  setupCheckinConfirmProtocolToggle();
  document.getElementById('account-checkin-confirm-start-form').addEventListener('submit', handleCheckinConfirmStart);

  document.getElementById('account-team-switch-btn').addEventListener('click', handleTeamSwitchBtnClick);
  document.getElementById('account-team-confirm-btn').addEventListener('click', handleTeamSwitchConfirm);
  document.getElementById('account-team-cancel-btn').addEventListener('click', closeTeamSwitchPicker);

  document.getElementById('account-password-form').addEventListener('submit', handlePasswordSubmit);
  document.getElementById('account-password-remove-btn').addEventListener('click', handlePasswordRemove);

  document.getElementById('account-totp-enable-btn').addEventListener('click', handleTotpEnableClick);
  document.getElementById('account-totp-enroll-cancel-btn').addEventListener('click', handleTotpEnrollCancel);
  document.getElementById('account-totp-activate-form').addEventListener('submit', handleTotpActivateSubmit);
  document.getElementById('account-totp-recovery-ack-btn').addEventListener('click', handleTotpRecoveryAck);
  document.getElementById('account-totp-disable-btn').addEventListener('click', handleTotpDisableClick);
  document.getElementById('account-totp-disable-cancel-btn').addEventListener('click', handleTotpDisableCancel);
  document.getElementById('account-totp-disable-form').addEventListener('submit', handleTotpDisableSubmit);

  document.getElementById('account-admin-claim-form').addEventListener('submit', handleAdminClaimSubmit);

  document.getElementById('account-contact-email-form').addEventListener('submit', handleContactEmailSubmit);
  document.getElementById('account-contact-email-use-identity-btn').addEventListener('click', handleUseIdentityEmailClick);

  document.getElementById('account-rotate-key-btn').addEventListener('click', handleRotateKeyBtnClick);
  document.getElementById('account-rotate-key-cancel-btn').addEventListener('click', handleRotateKeyCancel);
  document.getElementById('account-rotate-key-confirm-btn').addEventListener('click', handleRotateKeyConfirm);

  document.getElementById('account-delete-btn').addEventListener('click', handleDeleteAccountBtnClick);
  document.getElementById('account-delete-cancel-btn').addEventListener('click', handleDeleteAccountCancel);
  document.getElementById('account-delete-form').addEventListener('submit', handleDeleteAccountSubmit);

  loadAccount();
}

boot();
