const byId = (id) => document.getElementById(id);
const DAY_ORDER = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
const CALENDAR_START = 8 * 60;
const CALENDAR_END = 22 * 60;
const CALENDAR_STEP = 30;
const MAX_AVAILABILITY_RANGES = 28;
const CLUB_PAGE_SIZE = 12;
const CLUB_SYNONYMS = [
  ['badminton', 'racquet sports', 'racket sports'],
  ['photography', 'photo', 'photos', 'camera'],
  ['hiking', 'outdoors', 'outdoor', 'nature', 'trail', 'trails'],
  ['board games', 'tabletop games', 'tabletop'],
  ['coding', 'programming', 'computer science', 'software'],
  ['volunteering', 'volunteer', 'community service'],
  ['fitness', 'exercise', 'workout', 'workouts', 'gym'],
  ['painting', 'drawing', 'visual arts', 'art'],
  ['music', 'singing', 'choir', 'band'],
  ['dance', 'dancing'],
  ['reading', 'book', 'books', 'literature'],
  ['film', 'movie', 'movies', 'cinema'],
  ['cooking', 'cook', 'baking', 'bake', 'food'],
  ['sustainability', 'environment', 'climate'],
].map((group) => group.map(normalizeClubText));
let calendarDrag = null;
let suppressCalendarClickUntil = 0;
let clubCatalogPromise = null;
let clubRenderTimer = null;
const clubBrowseAll = new Set();
const clubVisibleCounts = new Map();
let authGeneration = 0;
let guestScrollBeforeAuth = 0;

const state = {
  me: null,
  authMode: 'register',
  view: 'match',
  availability: [],
  match: null,
  invitations: { incoming: [], outgoing: [] },
  events: [],
  activeEventId: null,
  eventDetail: null,
  connections: [],
  conversations: [],
  activeConversationId: null,
  lastMessagesKey: '',
  plans: [],
  plansConversationId: null,
  planFormOpen: false,
  planDraft: null,
  lastPlansKey: '',
  pendingPlanCount: 0,
  planCountKnown: false,
  chatDrafts: new Map(),
  clubCatalog: null,
  clubLoadState: 'idle',
  guideStep: 0,
};

function node(tag, className = '', textValue = '') {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (textValue) element.textContent = textValue;
  return element;
}

function messageText(error) {
  return error?.message || 'Something went wrong. Please try again.';
}

function authStamp() {
  return { generation: authGeneration, userId: state.me?.id ?? null };
}

function isCurrentAuth(stamp) {
  return stamp.userId !== null && stamp.generation === authGeneration && state.me?.id === stamp.userId;
}

async function request(path, method = 'GET', body) {
  const options = { method, credentials: 'same-origin', headers: { Accept: 'application/json' } };
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error('Could not reach the site. Check that the server is running.');
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error || `Request failed (${response.status}).`);
    error.status = response.status;
    throw error;
  }
  return data;
}

let noticeTimer;
function notice(text, isError = false) {
  const element = byId('notice');
  element.textContent = text;
  element.classList.toggle('is-error', isError);
  element.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { element.hidden = true; }, 5000);
}

function formError(id, text = '') {
  const element = byId(id);
  element.textContent = text;
  element.hidden = !text;
}

function formatTime(value) {
  if (!/^\d{2}:\d{2}$/.test(value || '')) return value || '';
  const [hour, minute] = value.split(':').map(Number);
  return `${hour % 12 || 12}:${String(minute).padStart(2, '0')} ${hour < 12 ? 'AM' : 'PM'}`;
}

function formatSlot(slot) {
  return `${slot.day}, ${formatTime(slot.start)}–${formatTime(slot.end)}`;
}

function firstName(name) {
  return String(name || '').trim().split(/\s+/)[0] || 'friend';
}

function initial(name) {
  return firstName(name).slice(0, 1).toUpperCase();
}

function parsedList(value) {
  const seen = new Set();
  return value.split(/[,\n]/).map((item) => item.trim()).filter((item) => {
    const key = item.toLocaleLowerCase();
    if (!key || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function normalizeClubText(value) {
  return String(value || '').normalize('NFKD').replace(/[\u0300-\u036f]/g, '')
    .toLowerCase().replace(/&/g, ' and ').replace(/[^\p{L}\p{N}]+/gu, ' ').trim().replace(/\s+/g, ' ');
}

function includesWholePhrase(text, phrase) {
  return Boolean(phrase) && (` ${text} `).includes(` ${phrase} `);
}

function clubTermMatches(text, term) {
  if (/[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u.test(term)) return text.includes(term);
  return text.split(' ').some((word) => term.length < 3 ? word === term : word.startsWith(term));
}

function clubTagScore(interest, tag) {
  if (interest === tag) return 12;
  if (includesWholePhrase(interest, tag)) return 9;
  if (interest.length >= 4 && includesWholePhrase(tag, interest)) return 7;
  if (CLUB_SYNONYMS.some((group) =>
    group.some((phrase) => includesWholePhrase(interest, phrase)) &&
    group.some((phrase) => includesWholePhrase(tag, phrase)))) return 5;
  return 0;
}

function rankClubs(clubs, interestItems) {
  const interests = [...new Map(interestItems.map((item) => [normalizeClubText(item), item.trim()])
    .filter(([normalized]) => normalized)).entries()];
  if (!interests.length) return [];
  const ranked = [];
  for (const club of clubs) {
    const tags = club.tags.map(normalizeClubText).filter(Boolean);
    const name = normalizeClubText(club.name);
    const description = normalizeClubText(club.description);
    let score = 0;
    let best = null;
    for (const [normalized, original] of interests) {
      let match = 0;
      for (const tag of tags) match = Math.max(match, clubTagScore(normalized, tag));
      match = Math.max(match, clubTagScore(normalized, name));
      if (normalized.length >= 4 && includesWholePhrase(description, normalized)) match = Math.max(match, 3);
      score += match;
      if (match && (!best || match > best.score)) best = { interest: original, score: match };
    }
    if (score > 0 && best) ranked.push({ club, score, reason: best.score >= 7
      ? `Matches your interest in ${best.interest}` : `Related to your interest in ${best.interest}` });
  }
  ranked.sort((a, b) => b.score - a.score || a.club.name.localeCompare(b.club.name) || a.club.url.localeCompare(b.club.url));
  return ranked;
}

function clubQueryScore(club, query) {
  const phrase = normalizeClubText(query);
  if (!phrase) return 0;
  const name = normalizeClubText(club.name);
  const tags = club.tags.map(normalizeClubText).filter(Boolean);
  const description = normalizeClubText(club.description);
  const fields = [name, ...tags, description];
  const terms = phrase.split(' ');
  if (!terms.every((term) => fields.some((field) => clubTermMatches(field, term)))) return 0;
  let score = 1;
  if (name === phrase) score += 120;
  else if (includesWholePhrase(name, phrase)) score += 100;
  else if (terms.every((term) => clubTermMatches(name, term))) score += 80;
  if (tags.some((tag) => tag === phrase)) score += 70;
  else if (tags.some((tag) => includesWholePhrase(tag, phrase))) score += 55;
  else if (tags.some((tag) => terms.every((term) => clubTermMatches(tag, term)))) score += 40;
  if (includesWholePhrase(description, phrase)) score += 15;
  for (const term of terms) {
    if (clubTermMatches(name, term)) score += 8;
    else if (tags.some((tag) => clubTermMatches(tag, term))) score += 5;
  }
  return score;
}

function searchClubs(clubs, query, interestItems) {
  const interestMatches = new Map(rankClubs(clubs, interestItems).map((result) => [result.club, result]));
  const results = [];
  for (const club of clubs) {
    const queryScore = clubQueryScore(club, query);
    if (!queryScore) continue;
    const interestMatch = interestMatches.get(club);
    results.push({ club, score: queryScore + Math.min(25, interestMatch?.score || 0), reason: interestMatch?.reason || '' });
  }
  results.sort((a, b) => b.score - a.score || a.club.name.localeCompare(b.club.name) || a.club.url.localeCompare(b.club.url));
  return results;
}

function safeClubUrl(value) {
  try {
    const url = new URL(value);
    return ['https:', 'http:'].includes(url.protocol) ? url.href : null;
  } catch { return null; }
}

function isClubSearchFallback(value) {
  try {
    const url = new URL(value);
    return url.hostname === 'one.illinois.edu' && url.pathname.replace(/\/$/, '') === '/club_signup' && url.searchParams.has('search');
  } catch { return false; }
}

async function loadClubCatalog() {
  if (state.clubLoadState === 'loaded') return;
  if (clubCatalogPromise) return clubCatalogPromise;
  state.clubLoadState = 'loading';
  renderClubSuggestions();
  clubCatalogPromise = (async () => {
    try {
      const response = await fetch('/clubs.json', { credentials: 'same-origin' });
      if (!response.ok) throw new Error('Club catalog unavailable.');
      const data = await response.json();
      if (!Array.isArray(data.clubs) || !safeClubUrl(data.browse_url)) throw new Error('Invalid club catalog.');
      state.clubCatalog = {
        browse_url: safeClubUrl(data.browse_url),
        updated_at: typeof data.updated_at === 'string' ? data.updated_at : '',
        clubs: data.clubs.filter((club) =>
          club && typeof club.name === 'string' && typeof club.description === 'string' &&
          Array.isArray(club.tags) && club.tags.every((tag) => typeof tag === 'string') &&
          safeClubUrl(club.url)),
      };
      state.clubLoadState = 'loaded';
    } catch {
      state.clubLoadState = 'error';
    } finally {
      clubCatalogPromise = null;
      renderClubSuggestions();
    }
  })();
  return clubCatalogPromise;
}

function clubLink(url, label, className = '') {
  const link = node('a', className, label);
  link.href = url;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  return link;
}

function renderClubList(id, interests, limit) {
  const target = byId(id);
  const status = byId(id.replace('-clubs-list', '-clubs-status'));
  const search = byId(id.replace('-clubs-list', '-club-search')).value.trim();
  target.replaceChildren();
  if (state.clubLoadState === 'idle' || state.clubLoadState === 'loading') {
    status.textContent = 'Loading the Illinois club directory…';
    return;
  }
  if (state.clubLoadState === 'error') {
    status.textContent = 'The club directory could not load.';
    const message = node('div', 'club-message');
    message.append(node('span', '', 'Club listings are unavailable right now. '));
    const retry = node('button', 'text-button', 'Try again');
    retry.type = 'button';
    retry.addEventListener('click', loadClubCatalog);
    message.append(retry);
    target.append(message);
    return;
  }
  const browsingAll = clubBrowseAll.has(id) || !interests.length;
  let results;
  if (search) {
    results = searchClubs(state.clubCatalog.clubs, search, interests);
    status.textContent = `${results.length.toLocaleString()} ${results.length === 1 ? 'club' : 'clubs'} found for “${search}”${interests.length && results.some((result) => result.reason) ? '. Your interests help rank the results.' : '.'}`;
  } else if (browsingAll) {
    const ranked = rankClubs(state.clubCatalog.clubs, interests);
    const rankedClubs = new Set(ranked.map((result) => result.club));
    const remaining = state.clubCatalog.clubs.filter((club) => !rankedClubs.has(club))
      .sort((a, b) => a.name.localeCompare(b.name) || a.url.localeCompare(b.url))
      .map((club) => ({ club, score: 0, reason: '' }));
    results = [...ranked, ...remaining];
    status.textContent = `Browse all ${results.length.toLocaleString()} Illinois clubs${ranked.length ? `, with ${ranked.length.toLocaleString()} interest matches first` : ''}.`;
  } else {
    results = rankClubs(state.clubCatalog.clubs, interests);
    status.textContent = `${results.length.toLocaleString()} ${results.length === 1 ? 'club matches' : 'clubs match'} your interests.`;
  }
  if (!results.length) {
    const empty = node('p', 'club-message');
    empty.textContent = search ? 'Try another club name or activity.' : 'Try another interest, or browse the full directory.';
    target.append(empty);
  } else {
    const visibleCount = clubVisibleCounts.get(id) || (search || browsingAll ? CLUB_PAGE_SIZE : limit);
    const grid = node('div', 'club-grid');
    for (const result of results.slice(0, visibleCount)) {
      const card = node('article', 'club-card');
      card.append(node('h4', '', result.club.name));
      if (result.club.description.trim()) card.append(node('p', 'club-description', result.club.description));
      if (result.reason) card.append(node('p', 'club-reason', result.reason));
      if (result.club.join_status === 'closed') {
        const membership = node('span', 'club-membership', 'Membership listed as closed');
        membership.title = 'Check the official page for current membership details';
        card.append(membership);
      }
      const links = node('div', 'club-card-links');
      const searchFallback = isClubSearchFallback(result.club.url);
      let linkLabel = 'View / join on OneIllinois ↗';
      if (searchFallback) linkLabel = 'Find on OneIllinois ↗';
      else if (result.club.join_status === 'closed') linkLabel = 'View on OneIllinois ↗';
      const link = clubLink(result.club.url, linkLabel, 'club-link');
      link.setAttribute('aria-label', `${searchFallback ? 'Find' : 'View'} ${result.club.name} on OneIllinois in a new tab`);
      links.append(link);
      const website = safeClubUrl(result.club.website_url);
      if (website && website !== result.club.url) links.append(clubLink(website, 'Club website ↗', 'club-link club-secondary-link'));
      card.append(links);
      grid.append(card);
    }
    target.append(grid);
  }
  const actions = node('div', 'club-list-actions');
  const visibleCount = clubVisibleCounts.get(id) || (search || browsingAll ? CLUB_PAGE_SIZE : limit);
  if (results.length > visibleCount) {
    const more = node('button', 'club-action', `Show ${Math.min(CLUB_PAGE_SIZE, results.length - visibleCount)} more (${(results.length - visibleCount).toLocaleString()} remaining)`);
    more.type = 'button';
    more.addEventListener('click', () => {
      clubVisibleCounts.set(id, visibleCount + CLUB_PAGE_SIZE);
      renderClubSuggestions();
    });
    actions.append(more);
  }
  if (!search && interests.length) {
    const toggle = node('button', 'club-action', browsingAll ? 'Back to interest matches' : 'Browse all clubs');
    toggle.type = 'button';
    toggle.addEventListener('click', () => {
      if (browsingAll) clubBrowseAll.delete(id);
      else clubBrowseAll.add(id);
      clubVisibleCounts.delete(id);
      renderClubSuggestions();
    });
    actions.append(toggle);
  }
  actions.append(clubLink(state.clubCatalog.browse_url, 'Open OneIllinois directory ↗', 'club-browse'));
  const updated = new Date(state.clubCatalog.updated_at);
  if (!Number.isNaN(updated.getTime())) actions.append(node('span', 'club-source-note',
    `OneIllinois snapshot updated ${updated.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' })}`));
  target.append(actions);
}

function renderClubSuggestions() {
  renderClubList('guest-clubs-list', parsedList(byId('guest-interests').value), 4);
  renderClubList('profile-clubs-list', [...parsedList(byId('hobbies-input').value), ...parsedList(byId('activities-input').value)], 4);
  renderClubList('match-clubs-list', [...(state.me?.hobbies || []), ...(state.me?.activities || [])], 3);
}

function scheduleClubSuggestions() {
  clearTimeout(clubRenderTimer);
  clubRenderTimer = setTimeout(renderClubSuggestions, 150);
}

function handleClubSearch(event) {
  const listId = event.target.id.replace('-club-search', '-clubs-list');
  clubVisibleCounts.delete(listId);
  scheduleClubSuggestions();
}

function setAuthMode(mode) {
  state.authMode = mode;
  const registering = mode === 'register';
  byId('register-tab').classList.toggle('is-active', registering);
  byId('register-tab').setAttribute('aria-pressed', String(registering));
  byId('login-tab').classList.toggle('is-active', !registering);
  byId('login-tab').setAttribute('aria-pressed', String(!registering));
  byId('name-field').hidden = !registering;
  byId('auth-name').required = registering;
  byId('auth-password').autocomplete = registering ? 'new-password' : 'current-password';
  byId('auth-title').textContent = registering ? 'Get started' : 'Welcome back';
  byId('auth-submit').replaceChildren(document.createTextNode(registering ? 'Create account ' : 'Sign in '), node('span', '', '↗'));
  formError('auth-error');
}

function renderGuestPreview() {
  const interest = parsedList(byId('guest-interests').value)[0]?.slice(0, 80) || 'badminton';
  byId('guest-preview-title').textContent = `A shared interest in ${interest} could start a plan.`;
  byId('guest-preview-interest').textContent = interest;
  byId('guest-preview-selected-time').textContent = byId('guest-preview-time').value;
}

function showGuestScreen() {
  authGeneration += 1;
  byId('auth-password').value = '';
  byId('guest-screen').hidden = false;
  byId('auth-screen').hidden = true;
  byId('app-screen').hidden = true;
  byId('guest-actions').hidden = false;
  byId('account-actions').hidden = true;
  renderGuestPreview();
  renderClubSuggestions();
}

function showAuthScreen(mode) {
  if (!byId('guest-screen').hidden) guestScrollBeforeAuth = window.scrollY;
  authGeneration += 1;
  setAuthMode(mode);
  byId('guest-screen').hidden = true;
  byId('auth-screen').hidden = false;
  byId('app-screen').hidden = true;
  byId('guest-actions').hidden = false;
  byId('account-actions').hidden = true;
  byId(mode === 'register' ? 'auth-name' : 'auth-email').focus();
}

function showSignedOut({ clearGuest = false } = {}) {
  authGeneration += 1;
  state.me = null;
  state.match = null;
  state.invitations = { incoming: [], outgoing: [] };
  state.events = [];
  state.activeEventId = null;
  state.eventDetail = null;
  state.connections = [];
  state.conversations = [];
  state.view = 'match';
  state.activeConversationId = null;
  state.lastMessagesKey = '';
  state.plans = [];
  state.plansConversationId = null;
  state.planFormOpen = false;
  state.planDraft = null;
  state.lastPlansKey = '';
  state.pendingPlanCount = 0;
  state.planCountKnown = false;
  state.chatDrafts.clear();
  state.availability = [];
  byId('hobbies-input').value = '';
  byId('activities-input').value = '';
  byId('guide-input').value = '';
  byId('event-name').value = '';
  byId('event-code').value = '';
  byId('account-name').textContent = '';
  byId('sidebar-greeting').textContent = '';
  byId('incoming-count').textContent = '';
  byId('outgoing-count').textContent = '';
  formError('profile-error');
  if (clearGuest) byId('guest-interests').value = '';
  for (const id of ['match-content', 'incoming-list', 'outgoing-list', 'event-list', 'event-detail', 'connections-list', 'conversation-list', 'chat-panel', 'guide-messages']) {
    byId(id).replaceChildren();
  }
  for (const view of document.querySelectorAll('.view')) view.hidden = view.id !== 'view-match';
  for (const button of document.querySelectorAll('.nav-button')) {
    const active = button.dataset.view === 'match';
    button.classList.toggle('is-active', active);
    if (active) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  }
  renderAvailability();
  renderCalendar();
  byId('plan-count').hidden = true;
  byId('plan-count').textContent = '';
  byId('invite-count').hidden = true;
  byId('invite-count').textContent = '';
  byId('messages-nav').setAttribute('aria-label', 'Messages');
  byId('notice').hidden = true;
  showGuestScreen();
}

async function showSignedIn(user, { guestInterests = [] } = {}) {
  authGeneration += 1;
  state.me = user;
  byId('guest-screen').hidden = true;
  byId('auth-screen').hidden = true;
  byId('app-screen').hidden = false;
  byId('guest-actions').hidden = true;
  byId('account-actions').hidden = false;
  byId('account-name').textContent = user.name;
  byId('sidebar-greeting').textContent = `Hi, ${firstName(user.name)}. Let's find your people.`;
  fillProfile(user);
  if (guestInterests.length) {
    const existing = parsedList(byId('hobbies-input').value);
    byId('hobbies-input').value = parsedList([...existing, ...guestInterests].join(', ')).join(', ');
    renderClubSuggestions();
  }
  byId('guest-interests').value = '';
  loadClubCatalog();
  const stamp = authStamp();
  await Promise.allSettled([loadInvitations(), loadConversations()]);
  if (!isCurrentAuth(stamp)) return;
  if (!hasCompleteProfile()) {
    showView('profile');
    notice(guestInterests.length ? 'Your interests are ready below. Add free time, then save.' : 'Add your interests and some free time to find a match.');
  } else {
    showView('match');
  }
}

function hasCompleteProfile() {
  if (!state.me) return false;
  const interests = [...(state.me.hobbies || []), ...(state.me.activities || [])];
  return interests.length > 0 && (state.me.availability || []).length > 0;
}

function showView(view) {
  state.view = view;
  for (const element of document.querySelectorAll('.view')) element.hidden = element.id !== `view-${view}`;
  for (const button of document.querySelectorAll('.nav-button')) {
    const active = button.dataset.view === view;
    button.classList.toggle('is-active', active);
    if (active) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  }
  if (view === 'match') loadMatch().catch((error) => notice(messageText(error), true));
  if (view === 'events') loadEvents().catch((error) => notice(messageText(error), true));
  if (view === 'invitations') loadInvitations().catch((error) => notice(messageText(error), true));
  if (view === 'messages') loadConversations().catch((error) => notice(messageText(error), true));
  if (view === 'profile') resetGuide();
  if (view === 'profile' || view === 'match') renderClubSuggestions();
  window.scrollTo({ top: 0, behavior: 'auto' });
}

function fillProfile(user) {
  byId('hobbies-input').value = (user.hobbies || []).join(', ');
  byId('activities-input').value = (user.activities || []).join(', ');
  state.availability = normalizeAvailability(user.availability || []);
  renderAvailability();
  renderCalendar();
  renderClubSuggestions();
}

function timeMinutes(value) {
  const [hour, minute] = value.split(':').map(Number);
  return hour * 60 + minute;
}

function minuteTime(value) {
  return `${String(Math.floor(value / 60)).padStart(2, '0')}:${String(value % 60).padStart(2, '0')}`;
}

function normalizeAvailability(slots) {
  const result = [];
  for (const day of DAY_ORDER) {
    const ranges = slots.filter((slot) => slot.day === day).map((slot) => ({
      start: timeMinutes(slot.start), end: timeMinutes(slot.end),
    })).filter((slot) => slot.start >= 0 && slot.start < slot.end && slot.end <= 1440)
      .sort((a, b) => a.start - b.start || a.end - b.end);
    const merged = [];
    for (const range of ranges) {
      const previous = merged[merged.length - 1];
      if (previous && range.start <= previous.end) previous.end = Math.max(previous.end, range.end);
      else merged.push({ ...range });
    }
    for (const range of merged) result.push({ day, start: minuteTime(range.start), end: minuteTime(range.end) });
  }
  return result;
}

function setAvailability(slots) {
  const normalized = normalizeAvailability(slots);
  if (normalized.length > MAX_AVAILABILITY_RANGES) {
    formError('profile-error', `You can save up to ${MAX_AVAILABILITY_RANGES} separate free-time ranges. Join nearby times or remove one first.`);
    renderCalendar();
    return false;
  }
  state.availability = normalized;
  formError('profile-error');
  renderAvailability();
  renderCalendar();
  return true;
}

function addInterval(day, start, end) {
  return setAvailability([...state.availability, { day, start: minuteTime(start), end: minuteTime(end) }]);
}

function removeInterval(day, start, end) {
  const next = [];
  for (const slot of state.availability) {
    if (slot.day !== day) { next.push(slot); continue; }
    const slotStart = timeMinutes(slot.start);
    const slotEnd = timeMinutes(slot.end);
    if (slotEnd <= start || slotStart >= end) { next.push(slot); continue; }
    if (slotStart < start) next.push({ day, start: slot.start, end: minuteTime(start) });
    if (slotEnd > end) next.push({ day, start: minuteTime(end), end: slot.end });
  }
  return setAvailability(next);
}

function coveredMinutes(day, start, end) {
  return state.availability.reduce((total, slot) => {
    if (slot.day !== day) return total;
    return total + Math.max(0, Math.min(end, timeMinutes(slot.end)) - Math.max(start, timeMinutes(slot.start)));
  }, 0);
}

function renderCalendar() {
  const calendar = byId('availability-calendar');
  calendar.replaceChildren();
  calendar.append(node('div', 'calendar-corner', 'Time'));
  for (const day of DAY_ORDER) calendar.append(node('div', 'calendar-day', day.slice(0, 3)));
  for (let start = CALENDAR_START; start < CALENDAR_END; start += CALENDAR_STEP) {
    const half = start % 60 !== 0;
    calendar.append(node('div', `calendar-time${half ? ' is-half' : ''}`, half ? '' : formatTime(minuteTime(start))));
    for (const day of DAY_ORDER) {
      const coverage = coveredMinutes(day, start, start + CALENDAR_STEP);
      const cell = node('button', `calendar-slot${half ? ' is-half' : ''}${coverage >= CALENDAR_STEP ? ' is-free' : coverage > 0 ? ' is-partial' : ''}`);
      cell.type = 'button';
      cell.dataset.day = day;
      cell.dataset.start = String(start);
      const status = coverage >= CALENDAR_STEP ? 'free' : coverage > 0 ? 'partly free' : 'not free';
      cell.setAttribute('aria-label', `${day} ${formatTime(minuteTime(start))} to ${formatTime(minuteTime(start + CALENDAR_STEP))}, ${status}`);
      cell.setAttribute('aria-pressed', coverage >= CALENDAR_STEP ? 'true' : coverage > 0 ? 'mixed' : 'false');
      cell.addEventListener('click', (event) => {
        if (event.detail !== 0 || Date.now() < suppressCalendarClickUntil) return;
        toggleCalendarCell(day, start);
      });
      calendar.append(cell);
    }
  }
}

function toggleCalendarCell(day, start) {
  if (coveredMinutes(day, start, start + CALENDAR_STEP) > 0) removeInterval(day, start, start + CALENDAR_STEP);
  else addInterval(day, start, start + CALENDAR_STEP);
}

function calendarCellAtPoint(event) {
  const found = document.elementFromPoint(event.clientX, event.clientY);
  const cell = found?.closest?.('.calendar-slot');
  return cell && byId('availability-calendar').contains(cell) ? cell : null;
}

function previewCalendarDrag() {
  const drag = calendarDrag;
  for (const cell of byId('availability-calendar').querySelectorAll('.calendar-slot')) {
    const start = Number(cell.dataset.start);
    const selected = drag && cell.dataset.day === drag.day && start >= Math.min(drag.anchor, drag.last) && start <= Math.max(drag.anchor, drag.last);
    cell.classList.toggle('is-preview-add', Boolean(selected && drag.mode === 'add'));
    cell.classList.toggle('is-preview-remove', Boolean(selected && drag.mode === 'remove'));
  }
}

function calendarPointerDown(event) {
  if (event.pointerType === 'mouse' && event.button !== 0) return;
  const cell = event.target.closest?.('.calendar-slot');
  if (!cell) return;
  event.preventDefault();
  const start = Number(cell.dataset.start);
  calendarDrag = {
    pointerId: event.pointerId,
    day: cell.dataset.day,
    anchor: start,
    last: start,
    mode: coveredMinutes(cell.dataset.day, start, start + CALENDAR_STEP) > 0 ? 'remove' : 'add',
  };
  byId('availability-calendar').setPointerCapture(event.pointerId);
  previewCalendarDrag();
}

function calendarPointerMove(event) {
  if (!calendarDrag || calendarDrag.pointerId !== event.pointerId) return;
  const cell = calendarCellAtPoint(event);
  if (!cell || cell.dataset.day !== calendarDrag.day) return;
  const start = Number(cell.dataset.start);
  if (start === calendarDrag.last) return;
  calendarDrag.last = start;
  previewCalendarDrag();
}

function calendarPointerEnd(event) {
  if (!calendarDrag || calendarDrag.pointerId !== event.pointerId) return;
  if (event.type === 'pointerup') {
    calendarPointerMove(event);
    const { day, anchor, last, mode } = calendarDrag;
    const start = Math.min(anchor, last);
    const end = Math.max(anchor, last) + CALENDAR_STEP;
    calendarDrag = null;
    suppressCalendarClickUntil = Date.now() + 400;
    if (mode === 'add') addInterval(day, start, end);
    else removeInterval(day, start, end);
  } else {
    calendarDrag = null;
    previewCalendarDrag();
  }
}

function renderAvailability() {
  const list = byId('availability-list');
  list.replaceChildren();
  if (!state.availability.length) {
    list.append(node('span', 'form-note', 'No free times added yet.'));
    return;
  }
  state.availability.forEach((slot, index) => {
    const chip = node('span', 'availability-chip');
    chip.append(node('span', '', formatSlot(slot)));
    const remove = node('button', '', '×');
    remove.type = 'button';
    remove.setAttribute('aria-label', `Remove ${formatSlot(slot)}`);
    remove.addEventListener('click', () => {
      setAvailability(state.availability.filter((_, currentIndex) => currentIndex !== index));
    });
    chip.append(remove);
    list.append(chip);
  });
}

function addAvailability() {
  const slot = {
    day: byId('slot-day').value,
    start: byId('slot-start').value,
    end: byId('slot-end').value,
  };
  if (!slot.start || !slot.end || slot.start >= slot.end) {
    formError('profile-error', 'Choose an end time that comes after the start time.');
    return;
  }
  if (coveredMinutes(slot.day, timeMinutes(slot.start), timeMinutes(slot.end)) >= timeMinutes(slot.end) - timeMinutes(slot.start)) {
    formError('profile-error', 'That whole time is already on your profile.');
    return;
  }
  addInterval(slot.day, timeMinutes(slot.start), timeMinutes(slot.end));
}

function guideBubble(message, fromUser = false) {
  const container = byId('guide-messages');
  container.append(node('div', `guide-bubble${fromUser ? ' is-you' : ''}`, message));
  container.scrollTop = container.scrollHeight;
}

function resetGuide() {
  state.guideStep = 0;
  byId('guide-messages').replaceChildren();
  byId('guide-form').hidden = false;
  byId('guide-input').value = '';
  byId('guide-input').placeholder = 'Type a few hobbies, separated by commas';
  guideBubble('Hi! What hobbies and interests do you enjoy? You can list a few, separated by commas.');
}

function guideReply(event) {
  event.preventDefault();
  const input = byId('guide-input');
  const reply = input.value.trim();
  if (!reply) { input.focus(); return; }
  guideBubble(reply, true);
  input.value = '';
  if (state.guideStep === 0) {
    byId('hobbies-input').value = parsedList(reply).join(', ');
    renderClubSuggestions();
    state.guideStep = 1;
    input.placeholder = 'Badminton, board games, study together…';
    guideBubble('Nice. What activities would you like to do with someone else?');
  } else if (state.guideStep === 1) {
    byId('activities-input').value = parsedList(reply).join(', ');
    renderClubSuggestions();
    state.guideStep = 2;
    byId('guide-form').hidden = true;
    guideBubble('Great! Pick times on the calendar or enter exact times below, then save. I’ll look for one person with a shared interest and a shared time.');
    byId('calendar-scroll').focus();
  }
}

async function saveProfile(event) {
  event.preventDefault();
  const hobbies = parsedList(byId('hobbies-input').value);
  const activities = parsedList(byId('activities-input').value);
  if (!hobbies.length && !activities.length) {
    formError('profile-error', 'Add at least one hobby or activity so we can find a match.');
    return;
  }
  if (!state.availability.length) {
    formError('profile-error', 'Add at least one time you’re free.');
    return;
  }
  if (state.availability.length > MAX_AVAILABILITY_RANGES) {
    formError('profile-error', `You can save up to ${MAX_AVAILABILITY_RANGES} separate free-time ranges.`);
    return;
  }
  formError('profile-error');
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  const button = byId('save-profile');
  button.disabled = true;
  try {
    const data = await request('/api/profile', 'PATCH', { hobbies, activities, availability: state.availability });
    if (!isCurrentAuth(stamp)) return;
    state.me = data.user;
    fillProfile(data.user);
    notice('Profile saved. Looking for your match!');
    showView('match');
  } catch (error) {
    if (isCurrentAuth(stamp)) formError('profile-error', messageText(error));
  } finally {
    button.disabled = false;
  }
}

function emptyState(title, description, buttonText, onClick) {
  const card = node('div', 'empty-state');
  card.append(node('span', 'empty-icon', '✳'));
  card.append(node('h2', '', title));
  card.append(node('p', '', description));
  if (buttonText) {
    const button = node('button', 'button button-primary', buttonText);
    button.type = 'button';
    button.addEventListener('click', onClick);
    card.append(button);
  }
  return card;
}

async function loadMatch() {
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  const target = byId('match-content');
  if (!hasCompleteProfile()) {
    state.match = null;
    target.replaceChildren(emptyState('Tell us what you like.', 'Add a few interests and times you’re free. We’ll use both to suggest someone to meet.', 'Set up your profile', () => showView('profile')));
    return;
  }
  target.replaceChildren(node('div', 'small-empty', 'Looking for a shared interest and a shared time…'));
  const data = await request('/api/match');
  if (!isCurrentAuth(stamp)) return;
  state.match = data.match;
  renderMatch();
}

function renderMatch() {
  const target = byId('match-content');
  target.replaceChildren();
  const match = state.match;
  if (!match) {
    const empty = emptyState('No match at a shared time yet.', 'Try adding another activity or free time. To test with a friend, create a second account in another browser or private window.', 'Edit interests and times', () => showView('profile'));
    const retry = node('button', 'button button-outline', 'Check again');
    retry.type = 'button';
    retry.style.marginLeft = '8px';
    retry.addEventListener('click', () => loadMatch().catch((error) => notice(messageText(error), true)));
    empty.append(retry);
    target.append(empty);
    return;
  }
  const card = node('article', 'match-card');
  const top = node('div', 'match-card-top');
  top.append(node('p', 'match-kicker', 'Your suggested match'));
  const person = node('div', 'match-person');
  person.append(node('span', 'person-avatar', initial(match.name)));
  const personText = node('div');
  personText.append(node('h2', '', match.name));
  personText.append(node('p', '', 'A shared interest and a time to meet'));
  person.append(personText);
  top.append(person);
  card.append(top);
  const body = node('div', 'match-card-body');
  const interests = [...(match.shared_activities || []), ...(match.shared_hobbies || [])];
  const sharedText = interests.length ? interests.join(', ') : 'the same interest';
  body.append(reason('✳', 'You both enjoy', sharedText));
  body.append(reason('◷', 'You’re both free', formatSlot(match.overlap)));
  const tags = node('div', 'tag-row');
  for (const interest of interests.slice(0, 8)) tags.append(node('span', 'tag', interest));
  body.append(tags);
  const form = node('form', 'invite-form');
  form.append(node('h3', '', 'Want to make a plan?'));
  const activityField = node('div', 'field');
  const activityLabel = node('label', '', 'Invite them to');
  activityLabel.htmlFor = 'invite-activity';
  const activitySelect = node('select');
  activitySelect.id = 'invite-activity';
  activitySelect.required = true;
  for (const interest of interests) {
    const option = node('option', '', interest);
    option.value = interest;
    activitySelect.append(option);
  }
  activityField.append(activityLabel, activitySelect);
  const messageField = node('div', 'field');
  const messageLabel = node('label', '', 'A note (optional)');
  messageLabel.htmlFor = 'invite-message';
  const messageInput = node('textarea');
  messageInput.id = 'invite-message';
  messageInput.rows = 2;
  messageInput.maxLength = 500;
  messageInput.placeholder = 'Hi! Want to play badminton together?';
  messageField.append(messageLabel, messageInput);
  const send = node('button', 'button button-primary', `Invite ${firstName(match.name)} ↗`);
  send.type = 'submit';
  const existingActions = node('div', 'match-actions');
  form.append(activityField, messageField, send, existingActions);
  const updateInvitationState = () => {
    const existing = state.invitations.outgoing.find((invitation) =>
      invitation.to_user_id === match.id &&
      invitation.status !== 'declined' &&
      invitation.activity.toLocaleLowerCase() === activitySelect.value.toLocaleLowerCase() &&
      invitation.day === match.overlap.day &&
      invitation.start === match.overlap.start &&
      invitation.end === match.overlap.end
    );
    existingActions.replaceChildren();
    messageField.hidden = send.hidden = Boolean(existing);
    if (!existing) return;
    existingActions.append(statusChip(existing.status));
    if (existing.status === 'pending') existingActions.append(node('span', 'form-note', 'Waiting for their reply. You can see the invitation under Invitations.'));
    if (existing.status === 'accepted' && existing.conversation_id) {
      const chat = node('button', 'button button-primary', 'Chat / plan again ↗');
      chat.type = 'button';
      chat.addEventListener('click', () => openConversation(existing.conversation_id));
      existingActions.append(chat);
    }
  };
  activitySelect.addEventListener('change', updateInvitationState);
  updateInvitationState();
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (send.hidden) return;
    const stamp = authStamp();
    if (!isCurrentAuth(stamp)) return;
    send.disabled = true;
    try {
      await request('/api/invitations', 'POST', {
        to_user_id: match.id,
        activity: activitySelect.value,
        day: match.overlap.day,
        start: match.overlap.start,
        end: match.overlap.end,
        message: messageInput.value.trim(),
      });
      if (!isCurrentAuth(stamp)) return;
      notice(`Invitation sent to ${firstName(match.name)}.`);
      await loadInvitations();
      if (isCurrentAuth(stamp)) renderMatch();
    } catch (error) {
      if (isCurrentAuth(stamp)) {
        notice(messageText(error), true);
        send.disabled = false;
      }
    }
  });
  body.append(form);
  card.append(body);
  target.append(card);
}

function reason(icon, heading, detail) {
  const row = node('div', 'reason-line');
  row.append(node('span', 'reason-icon', icon));
  const copy = node('div');
  copy.append(node('strong', '', heading));
  copy.append(node('p', '', detail));
  row.append(copy);
  return row;
}

function statusChip(status) {
  return node('span', `status-chip status-${status}`, status);
}

async function loadEvents() {
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  byId('event-list').replaceChildren(node('div', 'small-empty', 'Loading your events…'));
  const [eventsData, connectionsData] = await Promise.all([
    request('/api/events'),
    request('/api/meet-again'),
  ]);
  if (!isCurrentAuth(stamp)) return;
  state.events = eventsData.events;
  state.connections = connectionsData.connections;
  if (!state.events.some((event) => event.id === state.activeEventId)) {
    state.activeEventId = state.events[0]?.id || null;
  }
  renderEventList();
  renderConnections();
  if (state.activeEventId) await loadEventDetail(state.activeEventId);
  else renderEventDetail();
}

function renderEventList() {
  const list = byId('event-list');
  list.replaceChildren();
  if (!state.events.length) {
    list.append(node('div', 'small-empty', 'No events yet. Create one or join with a code after you meet people.'));
    return;
  }
  for (const event of state.events) {
    const button = node('button', `event-item${event.id === state.activeEventId ? ' is-active' : ''}`);
    button.type = 'button';
    button.append(node('strong', '', event.name));
    const count = event.attendee_count === 1 ? '1 person' : `${event.attendee_count} people`;
    button.append(node('span', '', count));
    button.addEventListener('click', () => {
      state.activeEventId = event.id;
      renderEventList();
      loadEventDetail(event.id).catch((error) => notice(messageText(error), true));
    });
    list.append(button);
  }
}

async function loadEventDetail(id) {
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  byId('event-detail').replaceChildren(node('div', 'small-empty', 'Loading the people at this event…'));
  const detail = await request(`/api/events/${id}`);
  if (!isCurrentAuth(stamp) || state.activeEventId !== id) return;
  state.eventDetail = detail;
  renderEventDetail();
}

function renderEventDetail() {
  const target = byId('event-detail');
  target.replaceChildren();
  const detail = state.eventDetail;
  if (!state.activeEventId || !detail || detail.event.id !== state.activeEventId) {
    target.append(node('div', 'small-empty', 'Choose an event to see who joined.'));
    return;
  }
  const card = node('div', 'event-detail-card');
  const heading = node('div', 'event-detail-header');
  heading.append(node('strong', '', detail.event.name));
  heading.append(node('p', '', 'Share this code with people who were there so they can join this space.'));
  const code = node('div', 'event-code');
  code.append(node('span', '', 'Event code'), node('strong', '', detail.event.code));
  const groupChat = node('button', 'button button-outline button-small', 'Open group chat ↗');
  groupChat.type = 'button';
  groupChat.setAttribute('aria-label', `Open group chat for ${detail.event.name}`);
  groupChat.addEventListener('click', () => openConversation(`event-${detail.event.id}`));
  const tools = node('div', 'event-detail-actions');
  tools.append(code, groupChat);
  heading.append(tools);
  card.append(heading);
  const attendees = node('div', 'attendee-list');
  const others = detail.attendees.filter((person) => person.id !== state.me.id);
  if (!others.length) {
    attendees.append(node('div', 'small-empty', 'You’re the first here. Share the event code so others can join.'));
  }
  for (const person of others) {
    const row = node('div', 'attendee-row');
    row.append(node('span', 'small-avatar', initial(person.name)));
    row.append(node('span', 'attendee-name', person.name));
    if (person.mutual) {
      row.append(node('span', 'status-chip status-accepted', 'You both chose each other'));
    } else if (person.selected_by_me) {
      row.append(node('span', 'quiet-status', 'You’d meet again'));
    } else {
      const button = node('button', 'button button-soft button-small', 'I’d meet again');
      button.type = 'button';
      button.setAttribute('aria-label', `Say you would meet ${person.name} again`);
      button.addEventListener('click', () => chooseMeetAgain(detail.event.id, person.id, person.name, button));
      row.append(button);
    }
    attendees.append(row);
  }
  card.append(attendees);
  target.append(card);
}

async function chooseMeetAgain(eventId, personId, name, button) {
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  button.disabled = true;
  try {
    const data = await request(`/api/events/${eventId}/meet-again`, 'POST', { to_user_id: personId });
    if (!isCurrentAuth(stamp)) return;
    notice(data.status === 'mutual'
      ? `You and ${firstName(name)} both want to meet again. You can chat now.`
      : 'Saved privately. A connection appears only if they choose you too.');
    await Promise.all([loadEventDetail(eventId), loadConnections(), loadConversations()]);
  } catch (error) {
    if (isCurrentAuth(stamp)) {
      notice(messageText(error), true);
      button.disabled = false;
    }
  }
}

async function loadConnections() {
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  const data = await request('/api/meet-again');
  if (!isCurrentAuth(stamp)) return;
  state.connections = data.connections;
  renderConnections();
}

function renderConnections() {
  const list = byId('connections-list');
  list.replaceChildren();
  if (!state.connections.length) {
    list.append(node('div', 'small-empty', 'No mutual connections yet. When you and someone from an event both choose each other, they’ll appear here.'));
    return;
  }
  for (const connection of state.connections) {
    const card = node('article', 'connection-card');
    const top = node('div', 'connection-card-top');
    top.append(node('span', 'small-avatar', initial(connection.other_user.name)));
    const title = node('div');
    title.append(node('strong', '', connection.other_user.name));
    title.append(node('span', '', `From ${connection.event.name}`));
    top.append(title);
    card.append(top);
    if (connection.suggestion) {
      card.append(node('p', 'connection-suggestion', `You could try ${connection.suggestion.activity} together on ${formatSlot(connection.suggestion.overlap)}.`));
    } else {
      card.append(node('p', '', 'You both want to meet again. Say hello and make a plan together.'));
    }
    const chat = node('button', 'button button-primary button-small', 'Chat / plan again ↗');
    chat.type = 'button';
    chat.addEventListener('click', () => openConversation(connection.conversation_id));
    card.append(chat);
    list.append(card);
  }
}

async function createEvent(event) {
  event.preventDefault();
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  const form = byId('create-event-form');
  if (!form.reportValidity()) return;
  const button = form.querySelector('button[type="submit"]');
  button.disabled = true;
  try {
    const data = await request('/api/events', 'POST', { name: byId('event-name').value.trim() });
    if (!isCurrentAuth(stamp)) return;
    byId('event-name').value = '';
    state.activeEventId = data.event.id;
    notice('Event space created. Share its code with people who were there.');
    await Promise.all([loadEvents(), loadConversations()]);
  } catch (error) {
    if (isCurrentAuth(stamp)) notice(messageText(error), true);
  } finally {
    button.disabled = false;
  }
}

async function joinEvent(event) {
  event.preventDefault();
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  const form = byId('join-event-form');
  if (!form.reportValidity()) return;
  const button = form.querySelector('button[type="submit"]');
  button.disabled = true;
  try {
    const data = await request('/api/events/join', 'POST', { code: byId('event-code').value.trim().toUpperCase() });
    if (!isCurrentAuth(stamp)) return;
    byId('event-code').value = '';
    state.activeEventId = data.event.id;
    notice(`Joined ${data.event.name}.`);
    await Promise.all([loadEvents(), loadConversations()]);
  } catch (error) {
    if (isCurrentAuth(stamp)) notice(messageText(error), true);
  } finally {
    button.disabled = false;
  }
}

async function loadInvitations() {
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  const data = await request('/api/invitations');
  if (!isCurrentAuth(stamp)) return;
  state.invitations = data;
  renderInvitations();
  const pending = state.invitations.incoming.filter((item) => item.status === 'pending').length;
  byId('invite-count').hidden = !pending;
  byId('invite-count').textContent = String(pending);
  if (state.view === 'match' && state.match) renderMatch();
}

function renderInvitations() {
  byId('incoming-count').textContent = `(${state.invitations.incoming.length})`;
  byId('outgoing-count').textContent = `(${state.invitations.outgoing.length})`;
  renderInviteList('incoming-list', state.invitations.incoming, true);
  renderInviteList('outgoing-list', state.invitations.outgoing, false);
}

function renderInviteList(id, items, incoming) {
  const list = byId(id);
  list.replaceChildren();
  if (!items.length) {
    list.append(node('div', 'small-empty', incoming ? 'No invitations yet. When someone invites you, it will appear here.' : 'No invitations sent yet. Find a match and invite them to do something.'));
    return;
  }
  for (const invitation of items) list.append(inviteCard(invitation, incoming));
}

function inviteCard(invitation, incoming) {
  const card = node('article', 'invite-card');
  const who = incoming ? invitation.from_name : invitation.to_name;
  const top = node('div', 'invite-card-top');
  top.append(node('span', 'small-avatar', initial(who)));
  const person = node('div', 'invite-person');
  person.append(node('strong', '', who));
  person.append(node('span', '', incoming ? 'Invited you' : 'You invited them'));
  top.append(person, statusChip(invitation.status));
  card.append(top);
  card.append(node('p', 'invite-detail', invitation.activity));
  card.append(node('p', 'invite-time', formatSlot(invitation)));
  if (invitation.message) card.append(node('p', 'invite-message', invitation.message));
  const actions = node('div', 'invite-actions');
  if (incoming && invitation.status === 'pending') {
    const accept = node('button', 'button button-primary button-small', 'Accept');
    const decline = node('button', 'button button-danger button-small', 'Decline');
    accept.type = decline.type = 'button';
    accept.addEventListener('click', () => respondToInvitation(invitation.id, true, accept, decline));
    decline.addEventListener('click', () => respondToInvitation(invitation.id, false, accept, decline));
    actions.append(accept, decline);
  }
  if (invitation.status === 'accepted' && invitation.conversation_id) {
    const open = node('button', 'button button-outline button-small', 'Chat / plan again ↗');
    open.type = 'button';
    open.addEventListener('click', () => openConversation(invitation.conversation_id));
    actions.append(open);
  }
  if (actions.childNodes.length) card.append(actions);
  return card;
}

async function respondToInvitation(id, accept, acceptButton, declineButton) {
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  acceptButton.disabled = declineButton.disabled = true;
  try {
    const data = await request(`/api/invitations/${id}/respond`, 'POST', { accept });
    if (!isCurrentAuth(stamp)) return;
    notice(accept ? 'Invitation accepted. You can chat now.' : 'Invitation declined.');
    await Promise.all([loadInvitations(), loadConversations()]);
    if (isCurrentAuth(stamp) && accept && data.conversation?.id) openConversation(data.conversation.id);
  } catch (error) {
    if (isCurrentAuth(stamp)) {
      notice(messageText(error), true);
      acceptButton.disabled = declineButton.disabled = false;
    }
  }
}

async function loadConversations() {
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  const data = await request('/api/conversations');
  if (!isCurrentAuth(stamp)) return;
  state.conversations = data.conversations;
  updatePlanBadge(data.pending_plan_count || 0);
  if (!state.conversations.some((item) => item.id === state.activeConversationId)) {
    state.activeConversationId = state.conversations[0]?.id || null;
    state.lastMessagesKey = '';
    state.plans = [];
    state.plansConversationId = null;
    state.planFormOpen = false;
    state.planDraft = null;
    state.lastPlansKey = '';
  }
  renderConversationList();
  if (state.view === 'messages') {
    await loadMessages();
    const active = state.conversations.find((item) => item.id === state.activeConversationId);
    if (active?.source !== 'event_group') await loadPlans();
  }
}

function updatePlanBadge(count) {
  const next = Math.max(0, Number(count) || 0);
  if (state.planCountKnown && next > state.pendingPlanCount) {
    notice(next === 1 ? 'You have a new plan to answer in Messages.' : `You have ${next} plans to answer in Messages.`);
  }
  state.pendingPlanCount = next;
  state.planCountKnown = true;
  const badge = byId('plan-count');
  badge.hidden = next === 0;
  badge.textContent = String(next);
  byId('messages-nav').setAttribute('aria-label', next ? `Messages, ${next} plans to answer` : 'Messages');
}

function renderConversationList() {
  const list = byId('conversation-list');
  list.replaceChildren();
  if (!state.conversations.length) {
    list.append(node('div', 'small-empty', 'No chats yet. Join an event, accept an invitation, or connect after meeting someone to start one.'));
    return;
  }
  for (const conversation of state.conversations) {
    const item = node('button', `conversation-item${conversation.id === state.activeConversationId ? ' is-active' : ''}`);
    item.type = 'button';
    if (conversation.source === 'event_group') {
      const title = conversation.title || conversation.event_name;
      const people = conversation.member_count === 1 ? '1 person' : `${conversation.member_count} people`;
      item.append(node('strong', '', title));
      item.append(node('span', 'group-meta', `Group · ${people}`));
      if (conversation.last_message?.body) item.append(node('span', '', conversation.last_message.body));
      item.setAttribute('aria-label', `${title}, group chat with ${people}`);
    } else {
      item.append(node('strong', '', conversation.other_user.name));
      item.append(node('span', '', conversation.last_message?.body || (conversation.source === 'meet_again' ? `Met at ${conversation.event_name}` : conversation.activity)));
    }
    item.addEventListener('click', () => {
      state.activeConversationId = conversation.id;
      state.lastMessagesKey = '';
      state.plans = [];
      state.plansConversationId = null;
      state.planFormOpen = false;
      state.planDraft = null;
      state.lastPlansKey = '';
      renderConversationList();
      loadMessages().then(() => conversation.source === 'event_group' ? undefined : loadPlans()).catch((error) => notice(messageText(error), true));
    });
    list.append(item);
  }
}

function openConversation(id) {
  state.activeConversationId = id;
  state.lastMessagesKey = '';
  state.plans = [];
  state.plansConversationId = null;
  state.planFormOpen = false;
  state.planDraft = null;
  state.lastPlansKey = '';
  showView('messages');
}

async function loadPlans() {
  const id = state.activeConversationId;
  const stamp = authStamp();
  if (id === null || !isCurrentAuth(stamp)) return;
  const conversation = state.conversations.find((item) => item.id === id);
  if (conversation?.source === 'event_group') return;
  const data = await request(`/api/conversations/${encodeURIComponent(id)}/plans`);
  if (!isCurrentAuth(stamp) || state.activeConversationId !== id) return;
  state.plans = data.plans;
  state.plansConversationId = id;
  const key = JSON.stringify({
    suggestion: conversation?.suggestion || null,
    plans: data.plans.map((plan) => [plan.id, plan.status, plan.responded_at]),
  });
  if (key !== state.lastPlansKey || !byId('plan-panel')) {
    state.lastPlansKey = key;
    renderPlanPanel();
  }
}

function renderPlanPanel() {
  const panel = byId('plan-panel');
  if (!panel) return;
  panel.replaceChildren();
  const conversation = state.conversations.find((item) => item.id === state.activeConversationId);
  if (!conversation) return;
  const top = node('div', 'plan-panel-top');
  const heading = node('div');
  heading.append(node('h3', '', 'Make another plan'));
  const suggestion = conversation.suggestion;
  heading.append(node('p', '', suggestion
    ? `You both enjoy ${suggestion.activity} and are free ${formatSlot(suggestion.overlap)}.`
    : 'There is no shared interest and free time yet. You can still chat below.'));
  top.append(heading);
  const toggle = node('button', 'button button-soft button-small', 'Plan again');
  toggle.type = 'button';
  toggle.disabled = !suggestion;
  toggle.setAttribute('aria-expanded', String(state.planFormOpen));
  if (!suggestion) toggle.title = 'Both people need a shared interest and free time in their profiles.';
  toggle.addEventListener('click', () => {
    state.planFormOpen = !state.planFormOpen;
    if (state.planFormOpen && !state.planDraft) {
      state.planDraft = {
        activity: suggestion.activity,
        day: suggestion.overlap.day,
        start: suggestion.overlap.start,
        end: suggestion.overlap.end,
      };
    }
    renderPlanPanel();
    if (state.planFormOpen) byId('plan-activity')?.focus();
  });
  top.append(toggle);
  panel.append(top);
  if (state.planFormOpen && suggestion) panel.append(buildPlanForm(conversation));
  if (state.plansConversationId !== conversation.id || !state.plans.length) return;
  const history = node('div', 'plan-history');
  history.append(node('h4', '', 'Plans in this chat'));
  for (const plan of state.plans) history.append(buildPlanCard(plan, conversation));
  panel.append(history);
}

function buildPlanForm(conversation) {
  const form = node('form', 'plan-form');
  const intro = node('p', 'form-note', 'Suggest something you both enjoy at a time you are both free.');
  form.append(intro);
  const activityField = node('div', 'field');
  const activityLabel = node('label', '', 'Activity');
  activityLabel.htmlFor = 'plan-activity';
  const activityInput = node('input');
  activityInput.id = 'plan-activity';
  activityInput.type = 'text';
  activityInput.maxLength = 60;
  activityInput.required = true;
  activityInput.value = state.planDraft?.activity || '';
  activityField.append(activityLabel, activityInput);
  form.append(activityField);
  const times = node('div', 'plan-time-fields');
  const dayField = node('div', 'field');
  const dayLabel = node('label', '', 'Day');
  dayLabel.htmlFor = 'plan-day';
  const dayInput = node('select');
  dayInput.id = 'plan-day';
  for (const day of DAY_ORDER) {
    const option = node('option', '', day);
    option.value = day;
    dayInput.append(option);
  }
  dayInput.value = state.planDraft?.day || DAY_ORDER[0];
  dayField.append(dayLabel, dayInput);
  const startField = node('div', 'field');
  const startLabel = node('label', '', 'From');
  startLabel.htmlFor = 'plan-start';
  const startInput = node('input');
  startInput.id = 'plan-start';
  startInput.type = 'time';
  startInput.required = true;
  startInput.value = state.planDraft?.start || '';
  startField.append(startLabel, startInput);
  const endField = node('div', 'field');
  const endLabel = node('label', '', 'Until');
  endLabel.htmlFor = 'plan-end';
  const endInput = node('input');
  endInput.id = 'plan-end';
  endInput.type = 'time';
  endInput.required = true;
  endInput.value = state.planDraft?.end || '';
  endField.append(endLabel, endInput);
  times.append(dayField, startField, endField);
  form.append(times);
  const error = node('p', 'field-error');
  error.hidden = true;
  error.setAttribute('role', 'alert');
  const send = node('button', 'button button-primary button-small', `Send plan to ${firstName(conversation.other_user.name)}`);
  send.type = 'submit';
  form.append(error, send);
  const rememberDraft = () => {
    state.planDraft = { activity: activityInput.value, day: dayInput.value, start: startInput.value, end: endInput.value };
  };
  for (const input of [activityInput, dayInput, startInput, endInput]) input.addEventListener('input', rememberDraft);
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const stamp = authStamp();
    if (!isCurrentAuth(stamp)) return;
    if (!form.reportValidity()) return;
    rememberDraft();
    if (startInput.value >= endInput.value) {
      error.textContent = 'Choose an end time after the start time.';
      error.hidden = false;
      return;
    }
    send.disabled = true;
    try {
      await request(`/api/conversations/${encodeURIComponent(conversation.id)}/plans`, 'POST', {
        activity: activityInput.value.trim(), day: dayInput.value,
        start: startInput.value, end: endInput.value,
      });
      if (!isCurrentAuth(stamp)) return;
      state.planFormOpen = false;
      state.planDraft = null;
      state.lastPlansKey = '';
      notice(`Plan sent to ${firstName(conversation.other_user.name)}.`);
      await loadConversations();
    } catch (failure) {
      if (isCurrentAuth(stamp)) {
        error.textContent = messageText(failure);
        error.hidden = false;
        send.disabled = false;
      }
    }
  });
  return form;
}

function buildPlanCard(plan, conversation) {
  const incoming = plan.to_user_id === state.me.id;
  const card = node('div', 'plan-card');
  const head = node('div', 'plan-card-head');
  head.append(node('strong', '', incoming ? `${firstName(conversation.other_user.name)} suggested ${plan.activity}` : `You suggested ${plan.activity}`));
  head.append(statusChip(plan.status));
  card.append(head);
  card.append(node('p', '', formatSlot(plan)));
  if (incoming && plan.status === 'pending') {
    const actions = node('div', 'plan-card-actions');
    const accept = node('button', 'button button-primary button-small', 'Accept');
    const decline = node('button', 'button button-danger button-small', 'Decline');
    accept.type = decline.type = 'button';
    accept.addEventListener('click', () => respondToPlan(plan.id, true, accept, decline));
    decline.addEventListener('click', () => respondToPlan(plan.id, false, accept, decline));
    actions.append(accept, decline);
    card.append(actions);
  } else if (plan.status === 'pending') {
    card.append(node('p', 'form-note', 'Waiting for their reply.'));
  }
  return card;
}

async function respondToPlan(id, accept, acceptButton, declineButton) {
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  acceptButton.disabled = declineButton.disabled = true;
  try {
    await request(`/api/plans/${id}/respond`, 'POST', { accept });
    if (!isCurrentAuth(stamp)) return;
    state.lastPlansKey = '';
    notice(accept ? 'Plan accepted.' : 'Plan declined.');
    await loadConversations();
  } catch (failure) {
    if (isCurrentAuth(stamp)) {
      notice(messageText(failure), true);
      acceptButton.disabled = declineButton.disabled = false;
    }
  }
}

async function loadMessages() {
  const stamp = authStamp();
  if (!isCurrentAuth(stamp)) return;
  const panel = byId('chat-panel');
  const conversation = state.conversations.find((item) => item.id === state.activeConversationId);
  if (!conversation) {
    panel.replaceChildren();
    const empty = node('div', 'chat-empty');
    empty.append(node('span', '', '◌'), node('strong', '', 'Pick a conversation'), node('p', '', 'Your messages will appear here.'));
    panel.append(empty);
    return;
  }
  const data = await request(`/api/conversations/${conversation.id}/messages`);
  if (!isCurrentAuth(stamp) || state.activeConversationId !== conversation.id) return;
  const groupDetails = conversation.source === 'event_group' ? `:${conversation.title}:${conversation.member_count}` : '';
  const key = `${conversation.id}${groupDetails}:${data.messages.map((item) => item.id).join(',')}`;
  if (key === state.lastMessagesKey) return;
  state.lastMessagesKey = key;
  renderMessages(conversation, data.messages);
}

function renderMessages(conversation, messages) {
  const panel = byId('chat-panel');
  panel.replaceChildren();
  const group = conversation.source === 'event_group';
  const header = node('div', 'chat-header');
  header.append(node('strong', '', group ? (conversation.title || conversation.event_name) : conversation.other_user.name));
  if (group) {
    const people = conversation.member_count === 1 ? '1 person' : `${conversation.member_count} people`;
    header.append(node('span', '', `Group · ${people}`));
  } else if (conversation.source === 'meet_again') {
    const plan = conversation.day ? ` · ${conversation.activity} · ${formatSlot(conversation)}` : '';
    header.append(node('span', '', `Met at ${conversation.event_name}${plan}`));
  } else {
    header.append(node('span', '', `${conversation.activity} · ${formatSlot(conversation)}`));
  }
  panel.append(header);
  if (!group) {
    const planPanel = node('section', 'plan-panel');
    planPanel.id = 'plan-panel';
    planPanel.setAttribute('aria-label', 'Plans in this chat');
    panel.append(planPanel);
  }
  const scroll = node('div', 'message-scroll');
  if (!messages.length) scroll.append(node('div', 'small-empty', group ? 'Say hello to the group.' : 'Say hello and make a plan together.'));
  for (const message of messages) {
    const mine = message.sender_id === state.me.id;
    const bubble = node('div', `message-bubble${mine ? ' is-mine' : ''}`);
    if (group) bubble.append(node('strong', 'message-sender', mine ? 'You' : (message.sender_name || 'Member')));
    bubble.append(node('span', '', message.body));
    const timestamp = message.created_at ? new Date(message.created_at) : null;
    if (timestamp && !Number.isNaN(timestamp.valueOf())) bubble.append(node('small', '', timestamp.toLocaleString([], { dateStyle: 'short', timeStyle: 'short' })));
    scroll.append(bubble);
  }
  panel.append(scroll);
  const form = node('form', 'chat-compose');
  const input = node('input');
  input.type = 'text';
  input.maxLength = 2000;
  input.required = true;
  input.placeholder = group ? 'Message the group…' : `Message ${firstName(conversation.other_user.name)}…`;
  input.setAttribute('aria-label', group ? `Message the ${conversation.title || conversation.event_name} group` : `Message ${conversation.other_user.name}`);
  input.value = state.chatDrafts.get(conversation.id) || '';
  input.addEventListener('input', () => state.chatDrafts.set(conversation.id, input.value));
  const send = node('button', 'button button-primary button-small', 'Send');
  send.type = 'submit';
  form.append(input, send);
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const stamp = authStamp();
    if (!isCurrentAuth(stamp)) return;
    const body = input.value.trim();
    if (!body) return;
    send.disabled = true;
    try {
      await request(`/api/conversations/${conversation.id}/messages`, 'POST', { body });
      if (!isCurrentAuth(stamp)) return;
      input.value = '';
      state.chatDrafts.delete(conversation.id);
      state.lastMessagesKey = '';
      await loadMessages();
      await loadConversations();
    } catch (error) {
      if (isCurrentAuth(stamp)) {
        notice(messageText(error), true);
        send.disabled = false;
      }
    }
  });
  panel.append(form);
  if (!group) renderPlanPanel();
  scroll.scrollTop = scroll.scrollHeight;
}

async function handleAuth(event) {
  event.preventDefault();
  formError('auth-error');
  const form = byId('auth-form');
  if (!form.reportValidity()) return;
  const generation = authGeneration;
  const mode = state.authMode;
  const button = byId('auth-submit');
  button.disabled = true;
  const email = byId('auth-email').value.trim();
  const password = byId('auth-password').value;
  const body = mode === 'register' ? { name: byId('auth-name').value.trim(), email, password } : { email, password };
  try {
    const data = await request(mode === 'register' ? '/api/register' : '/api/login', 'POST', body);
    if (generation !== authGeneration) return;
    const guestInterests = mode === 'register' ? parsedList(byId('guest-interests').value) : [];
    form.reset();
    await showSignedIn(data.user, { guestInterests });
  } catch (error) {
    if (generation === authGeneration) formError('auth-error', messageText(error));
  } finally {
    button.disabled = false;
  }
}

async function init() {
  byId('header-signin').addEventListener('click', () => showAuthScreen('login'));
  byId('guest-create-account').addEventListener('click', () => showAuthScreen('register'));
  byId('guest-preview-signin').addEventListener('click', () => showAuthScreen('login'));
  byId('guest-preview-time').addEventListener('change', renderGuestPreview);
  byId('auth-back').addEventListener('click', () => {
    showGuestScreen();
    window.scrollTo({ top: guestScrollBeforeAuth, behavior: 'auto' });
  });
  byId('guest-interests').addEventListener('input', () => { renderGuestPreview(); scheduleClubSuggestions(); });
  for (const input of document.querySelectorAll('.club-search')) {
    input.addEventListener('input', handleClubSearch);
    input.addEventListener('keydown', (event) => { if (event.key === 'Enter') event.preventDefault(); });
  }
  byId('register-tab').addEventListener('click', () => setAuthMode('register'));
  byId('login-tab').addEventListener('click', () => setAuthMode('login'));
  byId('auth-form').addEventListener('submit', handleAuth);
  byId('logout-button').addEventListener('click', async () => {
    const stamp = authStamp();
    if (!isCurrentAuth(stamp)) return;
    try {
      await request('/api/logout', 'POST');
      if (isCurrentAuth(stamp)) showSignedOut({ clearGuest: true });
    } catch (error) {
      if (isCurrentAuth(stamp)) notice(messageText(error), true);
    }
  });
  for (const button of document.querySelectorAll('.nav-button')) button.addEventListener('click', () => showView(button.dataset.view));
  byId('add-slot').addEventListener('click', addAvailability);
  const calendar = byId('availability-calendar');
  calendar.addEventListener('pointerdown', calendarPointerDown);
  calendar.addEventListener('pointermove', calendarPointerMove);
  calendar.addEventListener('pointerup', calendarPointerEnd);
  calendar.addEventListener('pointercancel', calendarPointerEnd);
  byId('profile-form').addEventListener('submit', saveProfile);
  byId('hobbies-input').addEventListener('input', scheduleClubSuggestions);
  byId('activities-input').addEventListener('input', scheduleClubSuggestions);
  byId('guide-form').addEventListener('submit', guideReply);
  byId('create-event-form').addEventListener('submit', createEvent);
  byId('join-event-form').addEventListener('submit', joinEvent);
  setAuthMode('register');
  showSignedOut();
  loadClubCatalog();
  const initialGeneration = authGeneration;
  try {
    const data = await request('/api/me');
    if (initialGeneration === authGeneration) await showSignedIn(data.user);
  } catch (error) {
    if (initialGeneration === authGeneration && error.status !== 401) notice(messageText(error), true);
  }
  setInterval(() => {
    if (state.me && state.view === 'messages' && state.activeConversationId) loadMessages().catch(() => {});
  }, 5000);
  setInterval(() => {
    if (state.me) loadConversations().catch(() => {});
  }, 10000);
}

document.addEventListener('DOMContentLoaded', init);
