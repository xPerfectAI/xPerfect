"""In one person's chat the owner writes notes to the Expert; the person's own message keeps its Send again."""
import shutil
import subprocess

from test_o05_conversation_recovery import SOURCE, with_collaborators


def test_a_persons_chat_shows_notes_as_yours_and_sends_again_through_the_right_route():
    source = SOURCE.read_text(encoding="utf-8")
    start = source.index("const blockerMessages")
    body = source[start:source.index("async function refresh()", start)]
    node = shutil.which("node")
    assert node, "Node is required for the conversation page proof"
    code = r'''
const posts = [];
class El {
  constructor(tag){this.tag=tag;this.children=[];this.dataset={};this.hidden=false;this.value='';this.style={};this.scrollHeight=78;this.textContent='';this.listeners={};this.classList={add(){},remove(){}};}
  append(...c){this.children.push(...c);} replaceChildren(...c){this.children=c;}
  addEventListener(t,f){this.listeners[t]=f;} contains(){return false;} focus(){this.focused=true;}
}
const elements = {};
const $ = (id) => (elements[id] ||= new El('div'));
// Messages sit in rows with their writer's picture, name and time; read the messages themselves.
const msgs = () => $('messages').children.flatMap((c) => String(c.className).startsWith('chat-row') ? [c.children[1].children[c.children[1].children.length - 1]] : [c]);
globalThis.document = {createElement:(t)=>new El(t), cookie:'', activeElement:null,documentElement:{scrollHeight:0}};
const base = '/v1/coordinator/conversations'; const conversationId = 'c1'; let latest = null;
const states = {};
async function refresh() {}
globalThis.fetch = async (path, init) => { posts.push([path, JSON.parse(init.body || '{}')]); return {ok:true, status:200, json:async()=>({})}; };
''' + body + r'''
const framed = 'Note from your owner, written at T in your conversation with Pat on Teams.\nPat does not see this.\n\nCheck the earlier answer.';
const person = {turn_id:'ch-1', origin:'interactive', message:'New message from Pat on Teams at T.\n\nHello', blocker:'failed', request_id:'req-1', response_json:'', from_owner:false};
const note = {turn_id:'owner-n1', origin:'interactive', message:framed, blocker:'failed', request_id:'req-2', response_json:'', from_owner:true};
const chat = {expert:'Synthetic Expert', person:'Pat', channel:'Teams'};
render({turns:[person, note], goals:[], person_chat:chat});
if ($('note-hint').hidden || !$('note-hint').textContent.includes("Pat doesn't see this")) throw new Error('hint missing');
if ($('message').placeholder !== 'Write to Synthetic Expert') throw new Error('placeholder');
const bubbles = msgs().filter((c) => ['message person', 'message user'].includes(c.className));
if (bubbles[0].className !== 'message person' || bubbles[1].className !== 'message user' || bubbles[1].textContent !== 'Check the earlier answer.') throw new Error(JSON.stringify(bubbles.map(b => [b.className, b.textContent])));
// A note sent from the owner's own Chat shows the words the owner typed, not what the Expert noted there.
if (noteWords(framed.replace('Check the earlier answer.', "Tell Pat hello.\n\nWhat you noted in your owner's own Chat:\nSay hello to Pat.")) !== 'Tell Pat hello.') throw new Error('told note');
const ended = msgs().filter((c) => c.className === 'message');
const labels = ended.map((r) => r.children.map((c) => c.textContent));
if (JSON.stringify(labels) !== JSON.stringify([['Send again'], ['Send again', 'Edit']])) throw new Error(JSON.stringify(labels));
// The person's message runs again through the retry that keeps it; nothing new is typed into their chat.
await ended[0].children[0].listeners.click();
if (posts.at(-1)[0] !== '/v1/coordinator/conversations/c1/turns/ch-1/retry') throw new Error(JSON.stringify(posts.at(-1)));
// The owner's note goes again as a note, in the owner's own words.
await ended[1].children[0].listeners.click();
const resent = posts.at(-1);
if (resent[0] !== '/api/expert-conversations/c1/notes' || resent[1].idempotency_key !== 'resend:owner-n1' || resent[1].message !== 'Check the earlier answer.') throw new Error(JSON.stringify(resent));
await ended[1].children[1].listeners.click();
if ($('message').value !== 'Check the earlier answer.') throw new Error('edit restored the frame');
// Once retried, the person's message offers no second Send again.
render({turns:[person, {...person, turn_id:'interactive-retry-1', retry_of_turn_id:'ch-1', blocker:'', request_id:'req-3'}], goals:[], person_chat:chat});
const after = msgs().filter((c) => c.children.length);
if (after.length && after[0].children.some((c) => c.textContent === 'Send again')) throw new Error('second Send again');
// The owner's own Chat is unchanged.
render({turns:[{...person, from_owner:undefined}], goals:[]});
if (!$('note-hint').hidden) throw new Error('hint on own Chat');
const own = msgs().filter((c) => c.children.length)[0].children.map((c) => c.textContent);
if (JSON.stringify(own) !== JSON.stringify(['Send again', 'Edit'])) throw new Error(JSON.stringify(own));
'''
    result = subprocess.run([node, "--input-type=module"], input=with_collaborators(code), text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
