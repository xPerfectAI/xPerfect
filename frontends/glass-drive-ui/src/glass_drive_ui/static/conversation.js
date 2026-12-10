import { createLibrarySelection } from './personal-library.js?v=20261024polish1';
import { readAuthCookie } from './auth-cookies.js?v=20261024cookies1';
import { renderAccountIdentity } from './account-menu.js?v=20261024polish1';
import MarkdownIt from './vendor/markdown-it-15.0.3.mjs';
import { attachNativeControls } from './native-controls.js?v=20261024polish1';
import { initNeedsYou, ASK, CHANNEL_NAMES, channelMark } from './experts.js?v=20261210chat1';
import { comboSelect } from './combo-select.js?v=20261210chat1';

const $ = (id) => document.getElementById(id);
function autoResizeMessage() {
  const input = $('message');
  input.style.height = 'auto';
  const viewport = window.visualViewport?.height || window.innerHeight || 850;
  const maximum = Math.min(360, Math.max(78, viewport * .42));
  input.style.height = `${Math.min(Math.max(input.scrollHeight, 78), maximum)}px`;
  if (document.activeElement === input) $('composer').scrollIntoView({block:'nearest'});
}
const markdown = new MarkdownIt({html:false,linkify:false,typographer:false});
const base = '/v1/coordinator/conversations';
let conversationId = new URLSearchParams(location.search).get('id') || '';
let latest = null;
let timer;
let closed = false;
let submitting = false;
let draftKey = '';
let draftText = '';
let draftLibrarySignature = '';
let librarySelectionDirty = false;
let libraryOwnerReady = false;
const chatLibrary = createLibrarySelection({ button: $('chat-choose-library'), list: $('chat-library-selection'), scope: `chat.${conversationId || 'new'}`, onChange: () => { librarySelectionDirty = true; } });
const nativeWidgets = new Map();
const requestedProjectId = new URLSearchParams(location.search).get('project_id') || '';
const states = {accepted:'Accepted',queued:'Waiting to start',running:'Working',paused:'Paused',needs_input:'Needs your input',completed:'Complete',failed:'Could not finish',cancelled:'Stopped',interrupted:'Interrupted',blocked:'Blocked'};
const blockerMessages = Object.freeze({
  worker_account_reconnect_required:'Reconnect this worker’s account in Connections.',
  worker_review_required:'This worker needs review in Watch before it can receive work.',
  worker_unavailable:'This worker is unavailable for new work. Check its status in Watch.',
  provider_account_busy:'The connected AI is busy.',
  host_capacity:'The workspace is busy.',
  provider_unavailable:'The connected AI is unavailable.',
  provider_upstream_unavailable:'The connected AI is unavailable.',
  provider_auth_missing:'Reconnect the connected AI before retrying.',
  provider_auth_projection_unavailable:'Reconnect the connected AI before retrying.',
  provider_connected_account_reconnect_required:'Reconnect the connected AI before retrying.',
  provider_unauthorized:'Reconnect the connected AI before retrying.',
  shared_capacity_busy:'The workspace is busy.',
  shared_resource_authority_unavailable:'The workspace is preparing.',
  ParallelExecutionIsolationError:'The worker runtime is not ready. Check setup, then Retry.',
  HostCapacityError:'The workspace capacity check is unavailable. Retry after it recovers.',
  shared_linux_runtime_required:'Conversations with a connected account need xPerfect on a configured Linux host, such as the packaged install. On this computer, use Run project.',
  shared_runtime_unavailable:'Conversations with a connected account need xPerfect on a configured Linux host, such as the packaged install. On this computer, use Run project.',
  shared_configuration_required:'Conversations with a connected account need this deployment\'s shared workspace, which is not available. Use Run project for now.',
  shared_configuration_invalid:'Conversations with a connected account need this deployment\'s shared workspace, which is not available. Use Run project for now.',
  shared_storage_authority_unavailable:'Conversations with a connected account need this deployment\'s shared workspace, which is not available. Use Run project for now.',
  shared_account_projection_unavailable:'Conversations with a connected account need this deployment\'s shared workspace, which is not available. Use Run project for now.',
  shared_owner_storage_unavailable:'Conversations with a connected account need this deployment\'s shared workspace, which is not available. Use Run project for now.',
  shared_account_container_unavailable:'Conversations with a connected account need this deployment\'s shared workspace, which is not available. Use Run project for now.',
  shared_account_recovery_pending:'A connected account is being recovered. Try again shortly.',
});
// A blocker no retry can clear on this deployment offers no Retry.
const unavailableHere = new Set(['shared_linux_runtime_required', 'shared_runtime_unavailable']);
function blockerMessage(code) {
  return blockerMessages[code] || 'The AI is unavailable right now.';
}
// A goal the runtime refused to start says so, and why, instead of seeming to wait.
function goalStateLabel(goal) {
  const state=goal.control_state || goal.state;
  return goal.state === 'blocked' && goal.blocker ? `Blocked: ${blockerMessage(goal.blocker)}` : states[state] || state;
}
// Why a connected account's conversation cannot start here, before anything is typed.
function connectedUnavailableMessage(code) {
  return blockerMessages[code]
    || 'Conversations with a connected account are not available on this deployment right now. Use Run project for now.';
}
// Account/model failures need a setup change before another provider request.
const endedSetupRequired = new Set(['model_configuration_required', 'provider_auth_missing', 'provider_connected_account_reconnect_required', 'provider_unauthorized']);
// A turn whose provider attempt already ran has a final outcome; Retry would replay it.
function endedMessage(code) {
  if (endedSetupRequired.has(code)) return code === 'model_configuration_required'
    ? 'The selected model is unavailable for this account. Check the account and model in Connections.'
    : 'Reconnect or verify the selected account in Connections before trying again.';
  return code === 'cancelled' ? 'You stopped this reply.'
    : code === 'native_input_expired' ? 'The AI stopped because a request for your response expired.'
    : 'The AI could not finish this reply.';
}

function node(tag, text, className) {
  const result = document.createElement(tag);
  if (text !== undefined) result.textContent = text;
  if (className) result.className = className;
  return result;
}
function assistantMessage(text, writing=false) {
  const message=node('div',undefined,writing ? 'message assistant writing' : 'message assistant');
  // markdown-it escapes raw HTML and rejects unsafe link schemes by default.
  message.innerHTML=markdown.render(text);
  return message;
}
// In one person's chat the owner writes a note to the Expert; the person never sees it.
const notesPath = () => `/api/expert-conversations/${encodeURIComponent(conversationId)}/notes`;
// A note sent from the owner's own Chat shows the owner's typed words; what the Expert noted there follows them.
function noteWords(message) {
  if (!(String(message || '').startsWith('Note from your owner') && message.includes('\n\n'))) return message;
  return message.slice(message.indexOf('\n\n') + 2).split("\n\nWhat you noted in your owner's own Chat:\n")[0];
}
// A person's message arrives framed with who wrote, where and when; the page shows their own words.
function personWords(message) {
  return String(message || '').startsWith('New message from ') && message.includes('\n\n') ? message.slice(message.indexOf('\n\n') + 2) : message;
}
function showPersonChat(chat) {
  $('note-hint').hidden = !chat;
  $('note-hint').textContent = chat ? `You're writing to ${chat.expert} as its owner. ${chat.person} doesn't see this. Anything for ${chat.person} waits for your Approve.` : '';
  if (chat) $('message').placeholder = `Write to ${chat.expert}`;
}
function csrf() {
  return readAuthCookie('glasshive_csrf');
}
async function api(path, method='GET', body) {
  const response = await fetch(path, {method, credentials:'same-origin', headers:{'Content-Type':'application/json','X-GlassHive-CSRF':csrf()}, ...(body === undefined ? {} : {body:JSON.stringify(body)})});
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    if (response.status === 401) throw new Error('Sign in to continue. Your message is still here.');
    if (['coordinator_not_configured', 'model_configuration_required'].includes(result.detail?.code)) throw new Error(result.detail.message);
    if (response.status === 403) throw new Error('This conversation is not available to this account.');
    if ([400, 409, 503].includes(response.status) && typeof result.detail === 'string' && result.detail.length <= 300)
      throw new Error(result.detail);
    if ([409, 422].includes(response.status) && typeof result.detail?.message === 'string' && result.detail.message.length <= 300)
      throw new Error(result.detail.message);
    throw new Error('Could not complete that action. Try again.');
  }
  return result;
}
let statusErrorSource = '';
function showError(error, source='action') {
  statusErrorSource=source;
  $('status').textContent=error.message;
  $('status').classList.add('error');
}
function clearError(source='') {
  if (!statusErrorSource || (source && statusErrorSource!==source)) return;
  statusErrorSource='';
  $('status').textContent='';
  $('status').classList.remove('error');
}
function action(label, fn) {
  const button = node('button', label); button.type='button';
  button.addEventListener('click', async () => {button.disabled=true; try {await fn(); await refresh();clearError();} catch (error) {showError(error);} finally {button.disabled=false;}});
  return button;
}
// The owner's Chat with Experts, laid out like a team chat: the Experts and their chats in a list beside the open
// chat, with a box that narrows the list as you type. Bare /conversation opens the Expert's main chat.
const CHAT_EXPERT_KEY = 'xperfect.chat-expert';
const SIDE_KEY = 'xperfect.chat-side';
const YOU_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><circle cx="12" cy="8" r="3.5"/><path d="M4.5 21v-2a7.5 7.5 0 0 1 15 0v2"/></svg>';
let expertChat = null;
let expertSettings = null;
let expertChats = [];
let expertList = null;
let expertsLoaded = false;
// What waits for the owner (the cards' own poll): each chat in the list shows how many of its cards wait.
let waiting = [];
const faces = new Map();
const channelName = (kind) => CHANNEL_NAMES[String(kind || '').toLowerCase()] || kind;
const initial = (name) => String(name || '').trim().charAt(0).toUpperCase() || '?';
// This tab's last list, so moving between chats (a new page) draws it at once instead of empty.
function recall(key) { try { return JSON.parse(sessionStorage.getItem(key) || 'null'); } catch (_) { return null; } }
function remember(key, value) { try { sessionStorage.setItem(key, JSON.stringify(value)); } catch (_) { /* Drawn from the server instead. */ } }
/** An Expert's face: its own picture, or its first letter until the picture arrives (or when it has none). */
function face(expert, mount) {
  mount.replaceChildren(node('span',initial(expert.name || 'E'),'chat-expert-initial'));
  if (!faces.has(expert.lineage_id)) {
    const kept=recall(`xperfect.face:${expert.lineage_id}`);
    faces.set(expert.lineage_id, typeof kept==='string' ? Promise.resolve(kept) : api(`/api/experts/${encodeURIComponent(expert.lineage_id)}/picture`)
      .then((result) => typeof result?.picture==='string' && result.picture.startsWith('data:image/png;base64,') ? result.picture : '')
      .then((url) => { remember(`xperfect.face:${expert.lineage_id}`, url); return url; })
      .catch(() => ''));
  }
  faces.get(expert.lineage_id).then((url) => { if (!url) return; const img=node('img'); img.src=url; img.alt=''; mount.replaceChildren(img); });
}
async function openOwnerChat(expertId) {
  const chat=await api(`/api/experts/${encodeURIComponent(expertId)}/chat`,'POST',{});
  location.assign(`/conversation?id=${encodeURIComponent(chat.conversation_id)}`);
}
function showExpert(chat) {
  const first=!expertChat;
  expertChat=chat;
  $('expert-bar').hidden=false;
  $('new-conversation').hidden=true;
  $('expert-name').textContent=chat.expert;
  $('expert-with').textContent=chat.person ? `With ${chat.person} · ${channelName(chat.channel)}` : 'Your chat';
  if (!chat.person) $('message').placeholder=`Write to ${chat.expert}`;
  if (!first) return;
  try { localStorage.setItem(CHAT_EXPERT_KEY, chat.lineage_id); } catch (_) { /* Chat still opens on an Expert. */ }
  face({lineage_id:chat.lineage_id,name:chat.expert},$('expert-face'));
  const kept=recall(SIDE_KEY);
  if (!expertList && Array.isArray(kept?.experts)) expertList=kept.experts;
  if (!chatsDrawn && Array.isArray(kept?.chats?.[chat.lineage_id])) expertChats=kept.chats[chat.lineage_id];
  renderSide();
  needsYou.render();
  void loadExpertChats(); void loadExperts(); void loadAsk();
}
function saveSide() {
  if (!expertChat) return;
  const kept=recall(SIDE_KEY) || {};
  remember(SIDE_KEY,{experts:(expertList || []).map(({lineage_id,name}) => ({lineage_id,name})),
    chats:{...(kept.chats || {}),[expertChat.lineage_id]:expertChats.map(({conversation_id,person,channel,last_at}) => ({conversation_id,person,channel,last_at}))}});
}
const stamp=(at) => { const date=new Date(at); return Number.isNaN(date.getTime()) ? '' : date.toLocaleString(undefined,{month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}); };
const plain=(text) => String(text || '').normalize('NFD').replace(/\p{M}/gu,'').toLocaleLowerCase();
const day=(at, time=false) => { const date=new Date(at); return Number.isNaN(date.getTime()) ? '' : date.toLocaleString(undefined,time ? {month:'short',day:'numeric',hour:'numeric',minute:'2-digit'} : {month:'short',day:'numeric'}); };
let sideRows = [];
let sideGroups = [];
let sideDrawn = '';
let activeRow = '';
/** The list: the Experts (when there is more than one), then the open Expert's chats: yours and each person's. */
function renderSide() {
  const side=$('chat-side');
  const experts=expertList || [];
  const people=[...expertChats];
  if (expertChat?.person && !people.some((item) => item.conversation_id===conversationId)) people.unshift({conversation_id:conversationId,channel:expertChat.channel,person:expertChat.person});
  // Nothing to move between: the one Expert's own chat is all there is.
  side.hidden=!expertChat || (experts.length<2 && !people.length);
  if (side.hidden) return;
  const count=(test) => waiting.filter(test).length;
  const lineage=expertChat.lineage_id;
  const drawn=JSON.stringify([conversationId,lineage,experts.map((item) => [item.lineage_id,item.name,count((w) => w.lineage_id===item.lineage_id)]),
    people.map((item) => [item.conversation_id,item.person,item.channel,item.last_at,count((w) => w.conversation_id===item.conversation_id)]),count((w) => w.lineage_id===lineage)]);
  if (drawn===sideDrawn) return;
  sideDrawn=drawn; sideRows=[]; sideGroups=[];
  const option=(id, label, find, mark, waits, here, open, extra=null, when='') => {
    const row=node('div',undefined,'chat-side-row'); row.id=`side-${id}`; row.setAttribute('role','option'); row.setAttribute('aria-selected','false');
    if (here) row.setAttribute('aria-current','page');
    row.dataset.find=plain(`${label} ${find} ${when}`);
    const name=node('span',label,'chat-side-name');
    row.append(mark,name);
    if (when) row.append(node('span',when,'chat-side-when'));
    if (extra) row.append(extra);
    if (waits) { const badge=node('span',String(waits),'chat-side-count'); badge.setAttribute('aria-label',`${waits} waiting for you`); row.append(badge); }
    row.open=open; row.here=here; row.waits=waits; row.addEventListener('click',() => openRow(row));
    sideRows.push(row);
    return row;
  };
  const group=(label, rows) => {
    const box=node('div',undefined,'chat-side-group'); box.setAttribute('role','group'); box.setAttribute('aria-label',label);
    box.append(node('p',label,'chat-side-label'),...rows); box.rows=rows; sideGroups.push(box);
    return box;
  };
  const groups=[];
  if (experts.length>1) groups.push(group('Experts',experts.map((item) => {
    const mark=node('span',undefined,'chat-side-face'); face(item,mark);
    const now=item.lineage_id===lineage;
    const row=option(`e-${item.lineage_id}`,item.name || 'Expert','',mark,now ? 0 : count((w) => w.lineage_id===item.lineage_id),false,() => openOwnerChat(item.lineage_id));
    if (now) { row.classList.add('chat-side-open'); row.now=true; }
    return row;
  })));
  const mine=node('span',undefined,'chat-side-face chat-side-you'); mine.innerHTML=YOU_ICON;
  const named={}; for (const item of people) named[item.person]=(named[item.person] || 0)+1;
  groups.push(group(expertChat.expert,[
    // Each request is counted once, on the chat it waits in (your own chat lists them all as well).
    option('own','Your chat',expertChat.expert,mine,count((w) => w.lineage_id===lineage && !people.some((item) => item.conversation_id===w.conversation_id)),!expertChat.person,() => openOwnerChat(lineage)),
    ...people.map((item) => {
      // A person with more than one chat: each says the day it was last used, and the time when the day is shared.
      const when=named[item.person]>1 && item.last_at ? day(item.last_at,people.some((other) => other!==item && other.person===item.person
        && other.last_at && day(other.last_at)===day(item.last_at))) : '';
      const mark=channelMark(String(item.channel || '').toLowerCase()); mark.title=channelName(item.channel);
      return option(`c-${item.conversation_id}`,item.person,channelName(item.channel),node('span',initial(item.person),'chat-side-face chat-side-person'),
        count((w) => w.conversation_id===item.conversation_id),Boolean(expertChat.person) && item.conversation_id===conversationId,
        () => location.assign(`/conversation?id=${encodeURIComponent(item.conversation_id)}`),mark,when);
    }),
  ]));
  $('chat-side-list').replaceChildren(...groups);
  $('chat-side-now').textContent=expertChat.person ? `${expertChat.expert} · ${expertChat.person}` : `${expertChat.expert} · Your chat`;
  $('chat-side-total').textContent=String(waiting.length); $('chat-side-total').hidden=!waiting.length;
  filterSide();
}
/** Typing narrows the list to the Experts and people it names (each word, in any order, accents ignored).
 *  The list fits the window, so it never needs a scroll of its own: the open chat and every chat with a request
 *  always show, the others in order while there is room, and the find box reaches the rest. */
function filterSide() {
  const typed=$('chat-find').value.trim();
  const words=plain(typed).split(' ').filter(Boolean);
  const matches=(row) => words.every((word) => row.dataset.find.includes(word));
  const must=(row) => Boolean(row.here || row.now || row.waits);
  const tall=globalThis.innerHeight || 0;
  let free=(tall ? Math.max(4,Math.floor((tall-150-sideGroups.length*45)/39)) : Infinity)-sideRows.filter((row) => matches(row) && must(row)).length;
  let more=0;
  sideGroups.forEach((box, index) => {
    // The Experts take at most a third of the room, so the open Expert's people always have most of it.
    let quota=index===sideGroups.length-1 ? free : Math.max(2,Math.floor(free/3));
    for (const row of box.rows) {
      if (!matches(row)) row.hidden=true;
      else if (must(row)) row.hidden=false;
      else if (quota>0 && free>0) { row.hidden=false; quota-=1; free-=1; }
      else { row.hidden=true; more+=1; }
    }
    box.hidden=box.rows.every((row) => row.hidden);
  });
  const shown=sideRows.filter((row) => !row.hidden);
  const note=!shown.length && typed ? 'No Expert or person by that name'
    : more ? `${more} more. ${typed ? 'Keep typing to narrow the list.' : 'Type a name to find them.'}` : '';
  $('chat-find-none').hidden=!note; $('chat-find-none').textContent=note;
  if (!shown.some((row) => row.id===activeRow)) activeRow=typed && shown[0] ? shown[0].id : '';
  markActive();
}
function markActive() {
  for (const row of sideRows) row.setAttribute('aria-selected',String(row.id===activeRow));
  if (activeRow) $('chat-find').setAttribute('aria-activedescendant',activeRow); else $('chat-find').removeAttribute?.('aria-activedescendant');
}
async function openRow(row) {
  if (row.here || row.busy) return;
  row.busy=true; row.classList.add('chat-side-busy');
  try { await row.open(); } catch (error) { row.busy=false; row.classList.remove('chat-side-busy'); showError(error); }
}
let chatsDrawn = false;
async function loadExpertChats() {
  let next=expertChats;
  try { next=(await api(`/api/experts/${encodeURIComponent(expertChat.lineage_id)}/chats`)).items || []; } catch (_) { next=expertChats; }
  const names=(list) => JSON.stringify(list.map((item) => [item.conversation_id,item.person,item.channel,item.last_at]));
  const changed=!chatsDrawn || names(next)!==names(expertChats);
  expertChats=next;
  if (changed) { chatsDrawn=true; saveSide(); renderSide(); }
  renderDrafting();
}
/** In the owner's own Chat: the Expert drafting in a person's chat now, from your note, before its card arrives. */
function renderDrafting() {
  const box=$('drafting'); if (!box) return;
  const busy=expertChat && !expertChat.person ? expertChats.filter((item) => item.drafting) : [];
  box.hidden=!busy.length;
  box.replaceChildren(...busy.map((item) => node('span',`${expertChat.expert} is drafting for ${item.person} on ${channelName(item.channel)}`,'chat-drafting-line')));
}

async function loadExperts() {
  if (expertsLoaded) return;
  expertsLoaded=true;
  try { expertList=(await api('/api/workspace-templates?state=active')).items || []; } catch (_) { expertList=expertList || []; }
  saveSide(); renderSide();
}
// Ask me first, as a little toggle beside Send: the Expert's own setting, saved as a new version like on its page.
async function loadAsk() {
  try { expertSettings=await api(`/api/experts/${encodeURIComponent(expertChat.lineage_id)}`); } catch (_) { return; }
  renderAsk();
}
function renderAsk() {
  const current=expertSettings?.expert?.ask_me_first;
  $('ask-mode').hidden=!ASK[current];
  if (!ASK[current]) return;
  $('ask-mode').replaceChildren(...Object.entries(ASK).map(([value,[text,hint]]) => {
    const option=node('label',undefined,'chat-ask-option'); option.title=hint;
    const radio=node('input'); radio.type='radio'; radio.name='ask-me-first'; radio.value=value; radio.checked=value===current;
    radio.addEventListener('change',() => saveAsk(value));
    option.append(radio,node('span',text));
    return option;
  }));
}
async function saveAsk(value) {
  $('ask-mode').querySelectorAll('input').forEach((input) => { input.disabled=true; });
  try {
    expertSettings=await api(`/api/experts/${encodeURIComponent(expertChat.lineage_id)}`,'PATCH',
      {expected_catalog_revision:expertSettings.catalog_revision,expert:{...expertSettings.expert,ask_me_first:value}});
    clearError();
  } catch (error) {
    showError(error);
    try { expertSettings=await api(`/api/experts/${encodeURIComponent(expertChat.lineage_id)}`); } catch (_) { /* Keep the last known setting. */ }
  }
  renderAsk();
  void needsYou.refresh();
}
/** Bare /conversation opens the main chat with the Expert last used here (or the first); without Experts, the
 *  start form stays as it was. A project link or New chat opens that form. */
async function startExpertChat() {
  const query=new URLSearchParams(location.search);
  if (conversationId || requestedProjectId || query.has('new')) return;
  const experts=(await api('/api/workspace-templates?state=active')).items || [];
  if (!experts.length) return;
  let last=''; try { last=localStorage.getItem(CHAT_EXPERT_KEY) || ''; } catch (_) { /* The first Expert then. */ }
  const chosen=experts.find((item) => item.lineage_id===last) || experts[0];
  const chat=await api(`/api/experts/${encodeURIComponent(chosen.lineage_id)}/chat`,'POST',{});
  conversationId=chat.conversation_id;
  chatLibrary.setScope(`chat.${conversationId}`);
  history.replaceState(null,'',`?id=${encodeURIComponent(conversationId)}`);
  expertList=experts; expertsLoaded=true;
}
/** Who wrote a message, for its row. */
function said(message, who) { message.who=who; return message; }
const clock=(at) => {
  const date=new Date(at); if (Number.isNaN(date.getTime())) return '';
  return date.toDateString()===new Date().toDateString() ? date.toLocaleTimeString(undefined,{hour:'numeric',minute:'2-digit'}) : stamp(at);
};
/** Each message in a row with its writer's picture, name and time, as a team chat shows it; the same writer's next
 *  messages within a few minutes join the row above. A line from xPerfect itself (an error, Retry) has no writer. */
function messageRows(messages) {
  let last=null;
  return messages.map((message) => {
    const who=message.who;
    if (!who) { last=null; message.classList.add?.('chat-notice'); return message; }
    const joined=last && last.key===who.key && last.tag===who.tag && Math.abs(Date.parse(who.at)-Date.parse(last.at))<300000;
    last=who;
    const row=node('div',undefined,joined ? 'chat-row chat-row-more' : 'chat-row');
    const picture=node('span',undefined,'chat-row-face');
    const main=node('div',undefined,'chat-row-main');
    if (!joined) {
      if (who.expert) face({lineage_id:who.expert.lineage_id,name:who.name},picture);
      else if (who.name) picture.append(node('span',initial(who.name),'chat-expert-initial'));
      else picture.innerHTML=YOU_ICON;
      const head=node('div',undefined,'chat-row-head');
      head.append(node('strong',who.name || 'You'));
      if (who.tag) head.append(node('span',who.tag,'chat-row-tag'));
      const time=node('time',clock(who.at)); time.dateTime=String(who.at || ''); head.append(time);
      main.append(head);
    }
    main.append(message); row.append(picture,main);
    return row;
  });
}
function render(snapshot) {
  latest=snapshot;
  if (snapshot.expert_chat) showExpert(snapshot.expert_chat);
  else $('new-conversation').hidden=false;
  const personChat=snapshot.person_chat || null;
  showPersonChat(personChat);
  if (libraryOwnerReady && !librarySelectionDirty && Array.isArray(snapshot.library?.refs)) {
    chatLibrary.setRefs(snapshot.library?.refs, snapshot.library.refs.map(ref => { const item = (snapshot.library.items || []).find(item => item.item_id === ref.item_id); return item ? `${item.name} · v${item.version}` : 'Saved Library item'; }));
  }
  const notLoaded = (snapshot.library?.context || []).filter(source => source.loaded === false && ['binary', 'over_limit'].includes(source.reason));
  $('chat-library-status').hidden = !notLoaded.length;
  $('chat-library-status').textContent = notLoaded.length ? 'Some selected files are not loaded for this Queen. Their full references stay available to its workers.' : '';
  const firstPresentation=$('messages').dataset.version===undefined;
  const nearLatest=firstPresentation || (typeof window!=='undefined' && window.scrollY+window.innerHeight>=document.documentElement.scrollHeight-96);
  $('conversation-project-field').hidden=true;
  $('conversation-assistant-field').hidden=true;
  $('conversation-connect').hidden=true;
  $('empty').hidden=snapshot.turns.length>0 || Boolean(expertChat);
  const messages=[];
  for (const turn of snapshot.turns) {
    const ai={key:'ai',name:expertChat?.expert || 'xPerfect',expert:expertChat,tag:personChat && turn.from_owner ? 'To you' : '',at:turn.created_at};
    if (turn.origin === 'interactive') messages.push(!personChat ? said(node('div',turn.message,'message user'),{key:'you',at:turn.created_at})
      : turn.from_owner ? said(node('div',noteWords(turn.message),'message user'),{key:'note',tag:`Note to ${personChat.expert}`,at:turn.created_at})
      : said(node('div',personWords(turn.message),'message person'),{key:'person',name:personChat.person,at:turn.created_at}));
    if (turn.response_json) {
      const response=JSON.parse(turn.response_json);
      for (const choice of response.choices || []) if (choice.message?.content) messages.push(said(assistantMessage(choice.message.content),ai));
    } else if (turn.partial_reply && !turn.blocker) {
      // The reply as far as it is written; the finished reply replaces it.
      messages.push(said(assistantMessage(turn.partial_reply, true),ai));
    }
    if (turn.origin === 'interactive' && turn.blocker && !turn.response_json && turn.request_id) {
      const ended=node('div',`${endedMessage(turn.blocker)} Your message is saved.`,'message');
      const resendKey=`resend:${turn.turn_id}`;
      // A person's own message is theirs: it is not sent again or edited from here.
      const resendable=!personChat || turn.from_owner;
      const savedKey=personChat ? `owner-${resendKey}` : resendKey;
      if (resendable && !endedSetupRequired.has(turn.blocker) && resendKey.length<=(personChat ? 150 : 160) && !snapshot.turns.some((item) => item.turn_id===savedKey)) {
        ended.append(action('Send again',() => personChat
          ? api(notesPath(),'POST',{idempotency_key:resendKey,message:noteWords(turn.message)})
          : api(`${base}/${encodeURIComponent(conversationId)}/turns`,'POST',{idempotency_key:resendKey,message:turn.message})));
      }
      if (resendable) ended.append(action('Edit',async () => {$('message').value=noteWords(turn.message);$('message').focus();autoResizeMessage();}));
      // The person's own message runs again as it was, through the retry that keeps it: the answer goes to them.
      if (!resendable && !endedSetupRequired.has(turn.blocker) && !snapshot.turns.some((item) => item.retry_of_turn_id===turn.turn_id)) {
        ended.append(action('Send again',() => api(`${base}/${encodeURIComponent(conversationId)}/turns/${encodeURIComponent(turn.turn_id)}/retry`,'POST')));
      }
      messages.push(ended);
    } else if (turn.origin === 'interactive' && turn.blocker && !turn.response_json && turn.retry_after_at) {
      messages.push(node('div',`${blockerMessage(turn.blocker)} Your message is saved and will start automatically.`,'message'));
    } else if (turn.origin === 'interactive' && turn.blocker && !turn.response_json) {
      const blocked=node('div',`${blockerMessage(turn.blocker)} Your message is saved.`,'message');
      if (!unavailableHere.has(turn.blocker)) {
        blocked.append(action('Retry',() => api(`${base}/${encodeURIComponent(conversationId)}/turns`,'POST',{idempotency_key:turn.turn_id,message:turn.message})));
      }
      messages.push(blocked);
    } else if (turn.origin === 'worker_results' && turn.blocker && !turn.response_json && turn.request_id) {
      const later=snapshot.turns.slice(snapshot.turns.indexOf(turn)+1);
      const laterReply=later.some((item)=>Boolean(item.response_json));
      const laterAttempt=later.some((item)=>item.origin==='worker_results' && item.message===turn.message);
      if (!laterReply && !laterAttempt) {
        const setupRequired=endedSetupRequired.has(turn.blocker);
        const failed=node('div',setupRequired
          ? `${endedMessage(turn.blocker)} The results are saved.`
          : 'I could not combine the completed work. The results are saved.','message');
        if (setupRequired) {
          const connection=node('a','Open Connections');
          connection.href='/#connections';
          failed.append(connection);
        }
        failed.append(action('Try combining again',() => api(`${base}/${encodeURIComponent(conversationId)}/turns/${encodeURIComponent(turn.turn_id)}/retry-result`,'POST')));
        messages.push(failed);
      }
    }
  }
  // Preserve active forms and text selection while status is unchanged.
  const digest=JSON.stringify(snapshot.turns);
  if ($('messages').dataset.version !== digest) {
    $('messages').replaceChildren(...messageRows(messages));
    $('messages').dataset.version=digest;
    if (messages.length && nearLatest && typeof window!=='undefined') window.requestAnimationFrame?.(() => window.scrollTo(0,document.documentElement.scrollHeight));
  }
  $('work').hidden=!snapshot.goals.some((goal)=>!goal.dismissed) && !(snapshot.foreground_native_runs || []).length;
  const goalDigest=JSON.stringify(snapshot.goals);
  if ($('goals').dataset.version !== goalDigest && !$('goals').contains(document.activeElement)) {
    const cards=snapshot.goals.filter((goal)=>!goal.dismissed).map((goal) => {
      const card=node('section',undefined,'goal'); card.append(node('p',goal.text),node('span',goalStateLabel(goal),'goal-state'));
      if (!goal.run_id && ['accepted','blocked'].includes(goal.state)) card.append(action('Stop',() => api(`${base}/${encodeURIComponent(conversationId)}/goals/${encodeURIComponent(goal.goal_id)}/control`,'POST',{action:'stop',run_id:'',idempotency_key:crypto.randomUUID()})));
      if (goal.run_id) {
        const controls=node('div',undefined,'goal-actions');
        const controlState=goal.control_state || goal.state;
        const control=(name,message='',key=crypto.randomUUID()) => api(`${base}/${encodeURIComponent(conversationId)}/goals/${encodeURIComponent(goal.goal_id)}/control`,'POST',{action:name,run_id:goal.control_run_id || goal.run_id,idempotency_key:key,message});
        const sharedReply=snapshot.goals.filter((item)=>item.run_id===goal.run_id).length>1;
        const can=(name)=>!Array.isArray(goal.actions)||goal.actions.includes(name);
        if (!sharedReply && can('retry') && goal.state==='failed' && goal.retryable) {
          const retryKey=crypto.randomUUID();
          controls.append(action('Retry',() => control('retry','',retryKey)));
        }
        if (!sharedReply && can('pause') && ['running','queued','needs_input'].includes(controlState)) controls.append(action('Pause',() => control('pause')));
        if (!sharedReply && can('resume') && controlState==='paused') controls.append(action('Resume',() => control('resume')));
        if (!sharedReply && ['running','queued','needs_input','paused'].includes(controlState) && can('stop')) controls.append(action('Stop',() => control('stop')));
        const guidanceActions=Array.isArray(goal.actions) ? ['message','queue','steer'].filter((name)=>can(name)) : (['running','queued','needs_input','paused'].includes(goal.state) ? ['steer'] : []);
        if (!sharedReply && guidanceActions.length) {
          const guide=node('details'); guide.append(node('summary','Give guidance'));
          const form=node('form',undefined,'steer-form'); const input=node('textarea'); input.setAttribute('aria-label','Guidance for this work'); input.required=true;
          const mode=node('select'); mode.setAttribute('aria-label','Guidance action');
          for(const name of guidanceActions){const option=node('option',name[0].toUpperCase()+name.slice(1));option.value=name;mode.append(option);}
          const send=node('button','Send guidance'); send.type='submit'; form.append(mode,input,send);
          let pendingGuidance=null;
          form.addEventListener('submit',async(event)=>{event.preventDefault();send.disabled=true;try{
            if(!pendingGuidance || pendingGuidance.action!==mode.value || pendingGuidance.message!==input.value) pendingGuidance={action:mode.value,message:input.value,key:crypto.randomUUID()};
            await control(pendingGuidance.action,pendingGuidance.message,pendingGuidance.key);pendingGuidance=null;guide.open=false;await refresh();clearError();
          }catch(error){showError(error);}finally{send.disabled=false;}});
          guide.append(form); card.append(guide);
        }
        if(!sharedReply && Array.isArray(goal.actions) && can('dismiss')) controls.append(action('Dismiss',async()=>{await control('dismiss');await refresh();}));
        const link=node('a','Open work'); link.href=`/watch/${encodeURIComponent(goal.worker_id)}`; controls.append(link); card.append(controls);
      }
      if (goal.has_result) {
        const result=node('details');const content=node('div',undefined,'result');result.append(node('summary','Result'),content);
        let offset=0;let loading=false;const more=action('Read more',load);
        async function load(){if(loading)return;loading=true;try{const page=await api(`${base}/${encodeURIComponent(conversationId)}/goals/${encodeURIComponent(goal.goal_id)}/result?offset=${offset}`);content.append(document.createTextNode(page.output_text));offset=page.next_offset;more.hidden=offset===null;}finally{loading=false;}}
        result.addEventListener('toggle',()=>{if(result.open && !content.textContent)load().catch(showError);});result.append(more);card.append(result);
      }
      return card;
    });
    $('goals').replaceChildren(...cards); $('goals').dataset.version=goalDigest;
  }
  const active=snapshot.turns.find((turn) => turn.request_id && !turn.response_json && !turn.blocker);
  $('stop-response').hidden=!active;
  $('stop-response').dataset.turn=active?.turn_id || '';
  // A saved turn can recover on Retry. Keep the status aligned with its live state.
  if (['Your message is saved. The AI is not available yet.', 'Working on your request.'].includes($('status').textContent))
    $('status').textContent=active ? 'Working on your request.' : '';
}
async function refresh() {
  if (!conversationId || closed) return;
  const snapshot=await api(`${base}/${encodeURIComponent(conversationId)}`);
  render(snapshot);
  await refreshNativeControls(snapshot);
}
async function refreshNativeControls(snapshot) {
  const active=new Map();
  for (const goal of snapshot.goals || []) {
    if (goal.worker_id && goal.run_id && ['running','needs_input'].includes(goal.control_state || goal.state)) {
      active.set(goal.worker_id,goal.control_run_id || goal.run_id);
    }
  }
  for (const run of snapshot.foreground_native_runs || []) {
    if (run.worker_id && run.run_id) active.set(run.worker_id,run.run_id);
  }
  for (const [workerId,entry] of nativeWidgets) {
    if (!active.has(workerId)) {entry.mount.remove();nativeWidgets.delete(workerId);}
  }
  for (const [workerId,runId] of active) {
    try {
      const state=await api(`/api/worker/${encodeURIComponent(workerId)}/native-control`);
      if (state.available===false || state.run_id!==runId) continue;
      let entry=nativeWidgets.get(workerId);
      if (!entry) {
        const mount=node('div');$('native-controls').append(mount);
        const widget=attachNativeControls(mount,workerId,{
          getJson:(path)=>api(path),
          postJson:(path,body)=>api(path,'POST',body),
          onResponseNeeded:({waiting})=>{document.title=waiting?'Response needed · xPerfect':'Chat · xPerfect';},
        });
        entry={mount,widget};nativeWidgets.set(workerId,entry);
      }
      entry.widget.updateLive(state);
    } catch (_) { /* A workspace without native controls still has its Watch link. */ }
  }
}
let chatTick = 1;
async function poll() {
  try {await refresh();clearError('poll');} catch (error) {showError(error,'poll');}
  // The Expert's chats: with each refresh in the owner's own Chat, where who it is drafting for shows; every
  // fifteen seconds in a person's chat, for the list.
  if (expertChat && document.visibilityState==='visible' && (!expertChat.person || chatTick++ % 10 === 0)) void loadExpertChats();
  if (!closed) timer=setTimeout(poll,1500);
}
async function loadProjects() {
  if (conversationId) { $('conversation-project-field').hidden=true; return; }
  try {
    const projects=await api('/api/conversation-projects');
    const select=$('conversation-project');
    for (const project of projects.items || []) {
      const option=node('option',project.title || project.project_id);
      option.value=project.project_id;
      select.append(option);
    }
    if (requestedProjectId && [...select.options].some((item)=>item.value===requestedProjectId)) select.value=requestedProjectId;
  } catch (error) { showError(error); }
}
async function loadAssistants() {
  if (conversationId) {
    try {
      const bootstrap = await api('/api/bootstrap');
      renderAccountIdentity(bootstrap.identity || {}, Boolean(bootstrap.csrf_token));
      chatLibrary.setOwnerScope(bootstrap.csrf_token ? bootstrap.draft_owner_scope : null); libraryOwnerReady = Boolean(bootstrap.csrf_token);
      if (latest && !librarySelectionDirty && Array.isArray(latest.library?.refs)) chatLibrary.setRefs(latest.library?.refs, latest.library.refs.map(ref => { const item = (latest.library.items || []).find(item => item.item_id === ref.item_id); return item ? `${item.name} · v${item.version}` : 'Saved Library item'; }));
    } catch (error) { showError(error); }
    return;
  }
  try {
    const [bootstrap,readiness]=await Promise.all([
      api('/api/bootstrap'),
      // Without readiness (an older runtime), every way to start stays offered, as before.
      api('/v1/coordinator/readiness').catch(() => null),
    ]);
    renderAccountIdentity(bootstrap.identity || {}, Boolean(bootstrap.csrf_token));
      chatLibrary.setOwnerScope(bootstrap.csrf_token ? bootstrap.draft_owner_scope : null); libraryOwnerReady = Boolean(bootstrap.csrf_token);
      if (latest && !librarySelectionDirty && Array.isArray(latest.library?.refs)) chatLibrary.setRefs(latest.library?.refs, latest.library.refs.map(ref => { const item = (latest.library.items || []).find(item => item.item_id === ref.item_id); return item ? `${item.name} · v${item.version}` : 'Saved Library item'; }));
    // The runtime's typed readiness decides; only a known failure withholds a way to start.
    const connectedCode=String(readiness?.connected_account?.code || '');
    const connectedHere=readiness?.connected_account?.available !== false;
    const defaultHere=readiness?.default?.available !== false;
    const select=$('conversation-assistant');
    const names={codex:'Codex',openai:'Codex',claude:'Claude Code',anthropic:'Claude Code',grok:'Grok Build',xai:'Grok Build'};
    const supportedIds=readiness?.connected_account?.supported_account_ids;
    const supportedAccounts=readiness?.connected_account?.supported_accounts || [];
    const profiles={'codex-cli':'Codex','claude-code':'Claude Code','grok-build':'Grok Build','direct-openai':'OpenAI · Direct','direct-anthropic':'Anthropic · Direct','direct-xai':'Grok · Direct'};
    const accounts=(connectedHere ? bootstrap.provider_accounts || [] : []).filter((account) =>
      account.status === 'ready' && account.account_id && names[String(account.provider || '').toLowerCase()]
      && (!Array.isArray(supportedIds) || supportedIds.includes(account.account_id)));
    const options=accounts.flatMap((account) => {
      const supported=supportedAccounts.find(item=>item.account_id===account.account_id);
      const assistant=profiles[supported?.profile] || names[String(account.provider).toLowerCase()];
      const auth=supported?.auth_method === 'api_key' ? ' · API key' : supported?.auth_method === 'bedrock' ? ' · Bedrock' : '';
      if (supported?.auth_method === 'bedrock' && supported.models?.length) return supported.models.map(model => {
        const option=node('option',`${assistant} · ${account.label || 'Connected account'} · Bedrock · ${model.native_model}`);
        option.value=model.id; option._accountId=account.account_id; option._modelId=model.id; return option;
      });
      const option=node('option',`${assistant} · ${account.label || 'Connected account'}${auth}`);
      option.value=account.account_id; return [option];
    });
    if (defaultHere && (bootstrap.workspace_type_options || []).some((item) => item.value === 'host' && !item.disabled)) {
      const option=node('option','AI on this computer'); option.value=''; options.push(option);
    }
    select.replaceChildren(...options);
    const preferred=String(bootstrap.user_preferences?.default_worker_profile || '');
    const matched=accounts.find((account) => ({codex:'codex-cli',openai:'codex-cli',claude:'claude-code',anthropic:'claude-code',grok:'grok-build',xai:'grok-build'})[String(account.provider).toLowerCase()] === preferred);
    select.value=options.find(option => (option._accountId || option.value) === (matched?.account_id || accounts[0]?.account_id))?.value || '';
    const available=options.length > 0;
    // Nothing here can start a conversation: ask for no input it could not use.
    $('send').disabled=!available;
    $('message').disabled=!available;
    $('conversation-assistant-field').hidden=!available;
    $('conversation-project-field').hidden=!available;
    $('new-conversation').hidden=false;
    // Connecting an assistant cannot help where a connected account's conversation cannot run.
    $('conversation-connect').hidden=available || !connectedHere;
    $('conversation-run-project').hidden=available || connectedHere;
    if (!available) $('status').textContent=connectedHere ? 'Connect an AI to start.' : connectedUnavailableMessage(connectedCode);
  } catch (error) {showError(error); $('send').disabled=true;}
}
$('composer').addEventListener('submit',async(event)=>{
  event.preventDefault();if(submitting)return;
  const message=$('message').value;if(!message.trim())return;
  submitting=true;$('send').disabled=true;clearError();$('status').textContent='';
  try {
    if (!conversationId) {
      const projectId=$('conversation-project').value;
      const assistant=$('conversation-assistant').selectedOptions?.[0];
      const accountId=assistant?._accountId || $('conversation-assistant').value;
      const modelId=assistant?._modelId || '';
      const created=await api(base,'POST',{
        ...(projectId ? {scope:{project_id:projectId}} : {}),
        ...(accountId ? {account_id:accountId} : {}),
        ...(modelId ? {model_id:modelId} : {}),
      });
      conversationId=created.conversation_id;
      chatLibrary.setScope(`chat.${conversationId}`);
      history.replaceState(null,'',`?id=${encodeURIComponent(conversationId)}`);
      $('conversation-project-field').hidden=true;
      $('conversation-assistant-field').hidden=true;
      $('conversation-connect').hidden=true;
    }
    const selectedLibrary = chatLibrary.refs(); const librarySignature = JSON.stringify(selectedLibrary);
    if(draftText!==message || draftLibrarySignature!==librarySignature){draftKey=crypto.randomUUID();draftText=message;draftLibrarySignature=librarySignature;}
    const submittedKey=draftKey;
    try {
      const receipt=latest?.person_chat
        ? await api(notesPath(),'POST',{idempotency_key:submittedKey,message})
        : await api(`${base}/${encodeURIComponent(conversationId)}/turns`,'POST',{idempotency_key:submittedKey,message,...(librarySelectionDirty || !latest ? {library_refs:selectedLibrary} : {})});
      $('message').value='';autoResizeMessage();draftText='';draftKey='';draftLibrarySignature='';librarySelectionDirty=false;
      if(receipt.state==='blocked')$('status').textContent='Your message is saved. The AI is not available yet.';
      await refresh();
    } catch (error) {
      // The response can fail after the runtime has saved the turn. Read the
      // durable turn before showing an error or allowing another Send.
      let snapshot;
      try {
        snapshot=await api(`${base}/${encodeURIComponent(conversationId)}`);
        render(snapshot);
      } catch (_) { /* Keep the draft for an idempotent retry. */ }
      const saved=snapshot?.person_chat
        ? snapshot.turns.find((turn) => turn.turn_id===`owner-${submittedKey}` && noteWords(turn.message)===message.trim())
        : snapshot?.turns?.find((turn) => turn.origin==='interactive' && turn.turn_id===submittedKey && turn.message===message);
      if (!saved) throw error;
      $('message').value='';autoResizeMessage();draftText='';draftKey='';draftLibrarySignature='';librarySelectionDirty=false;
      clearError();
      $('status').textContent=saved.response_json ? ''
        : saved.request_id && !saved.blocker ? 'Working on your request.'
        : 'Your message is saved. The AI is not available yet.';
    }
  }catch(error){showError(error);}finally{submitting=false;$('send').disabled=false;$('message').focus();}
});
$('stop-response').addEventListener('click',async()=>{try{await api(`${base}/${encodeURIComponent(conversationId)}/turns/${encodeURIComponent($('stop-response').dataset.turn)}/stop`,'POST');await refresh();clearError();}catch(error){showError(error);}});
$('new-conversation').addEventListener('click',()=>{location.href=`${location.pathname}?new=1`;});
$('message').addEventListener('input', autoResizeMessage);
window.addEventListener('resize', autoResizeMessage);
window.visualViewport?.addEventListener('resize', autoResizeMessage);
autoResizeMessage();
window.addEventListener('pagehide',()=>{closed=true;clearTimeout(timer);});
// What waits for the owner shows here too: all the Expert's cards in its main chat, one person's in theirs.
const needsYou = initNeedsYou({ mount: $('composer'), notices: false, inline: true, onChange: (items) => { waiting=items; renderSide(); },
  only: (item) => Boolean(expertChat) && item.lineage_id === expertChat.lineage_id
  && (!expertChat.person || item.conversation_id === conversationId) });
// A new chat's project and AI can be typed into, like the list.
comboSelect($('conversation-project')); comboSelect($('conversation-assistant'));
// The find box keeps focus while the arrows move through the list; Enter opens, Escape clears.
$('chat-find').addEventListener('input',() => { activeRow=''; filterSide(); });
$('chat-find').addEventListener('keydown',(event) => {
  const shown=sideRows.filter((row) => !row.hidden);
  if (event.key==='ArrowDown' || event.key==='ArrowUp') {
    event.preventDefault(); if (!shown.length) return;
    const at=shown.findIndex((row) => row.id===activeRow);
    const next=event.key==='ArrowDown' ? (at+1)%shown.length : (at<=0 ? shown.length-1 : at-1);
    activeRow=shown[next].id; markActive(); shown[next].scrollIntoView?.({block:'nearest'});
  } else if (event.key==='Enter') {
    const row=shown.find((item) => item.id===activeRow);
    if (row) { event.preventDefault(); void openRow(row); }
  } else if (event.key==='Escape') {
    if ($('chat-find').value) { event.preventDefault(); $('chat-find').value=''; activeRow=''; filterSide(); } else $('chat-find').blur();
  }
});
globalThis.addEventListener?.('resize',() => { if (sideRows.length) filterSide(); });
// On a phone the list folds into one line above the chat and opens in place.
$('chat-side-toggle').addEventListener('click',() => {
  const open=$('chat-side-toggle').getAttribute('aria-expanded')!=='true';
  $('chat-side-toggle').setAttribute('aria-expanded',String(open)); $('chat-side').classList[open ? 'add' : 'remove']('chat-side-unfolded');
});
// The start heading is hidden until the page knows no chat opens, so an open chat never flashes it.
startExpertChat().catch(() => { /* The start form stays, as without Experts. */ }).finally(() => {
  if (!conversationId) $('empty').hidden=false;
  loadProjects(); loadAssistants(); poll();
});

async function leaveAccount(scope, button) {
  button.disabled = true; chatLibrary.setOwnerScope(null); libraryOwnerReady = false;
  try {
    const result = await api('/auth/logout', 'POST', {scope});
    closed = true;
    clearTimeout(timer);
    location.assign(result.redirect_url || '/login');
  } catch (error) { showError(error); button.disabled = false; void loadAssistants(); }
}
$('switch-account')?.addEventListener('click', (event) => leaveAccount('provider', event.currentTarget));
$('local-sign-out')?.addEventListener('click', (event) => leaveAccount('local', event.currentTarget));
