'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '..', 'chat-composer.js'), 'utf8');

function fixture({ enabled=true, onSticker=async()=>{}, mobile=false }={}) {
  const node=()=>({
    kids:[], events:{}, value:'', dataset:{}, classList:{toggle(){}}, setAttribute(){},
    addEventListener(type, fn){this.events[type]=fn}, append(...nodes){this.kids.push(...nodes)},
    appendChild(child){this.append(child)}, replaceChildren(){this.kids=[]}, contains(){return false},
    blur(){this.events.blur?.()},
  });
  const nodes={}, $=id=>nodes[id]??=node(), posts=[], timers=[];
  const document={hidden:false,activeElement:null,hasFocus:()=>true,createElement:node,addEventListener(type,fn){this[type]=fn}};
  const window={veilIcon:()=>'',addEventListener(type,fn){this[type]=fn}};
  const pack={id:'p',name:'pack',stickers:[{name:'one'},{name:'two'}]};
  let now=60000, keyboard=false, media=false;
  if(mobile) window.veilMobile={isEditingDraft:()=>keyboard};
  const api=async(url,body)=>{
    posts.push({url,body});
    return {ok:true,json:async()=>({packs:[pack]})};
  };
  vm.runInNewContext(source,{window,document,Date:{now:()=>now},
    setTimeout:(fn,delay)=>{const t={fn,delay};timers.push(t);return t},clearTimeout:t=>{if(t)t.cleared=true}});
  const input=$('box'), root=$('composer'), stickers=window.createVeilStickerCatalog(api);
  const composer=window.createVeilComposer({$,input,root,api,clientId:'phone',enabled,stickers,stickerUrl:async()=>'',readFile:async()=>'',mediaActive:()=>media,
    stickerBlockReason:()=>'',onSticker,onChange(){}});
  return {$,input,document,window,composer,posts,timers,
    keyboard(open){keyboard=open;window['veil:composer-visibility']?.()},
    media(active){media=active;composer.sync()},
    advance(ms){now+=ms},
    signals:()=>posts.filter(p=>p.url==='/api/composing').map(p=>p.body),
  };
}

test('mobile keyboard, sticker and plus use live visibility, not typing idle time',async()=>{
  const f=fixture({mobile:true});
  const last=()=>f.signals().at(-1);
  f.keyboard(true);
  assert.equal(last().composing,true,'empty keyboard holds');
  f.advance(26000);
  f.timers.findLast(t=>!t.cleared).fn();
  assert.equal(last().composing,true,'an open keyboard renews its lease');
  f.keyboard(false);
  assert.equal(last().composing,false,'closing the keyboard releases immediately');
  f.composer.setPanel('plus');
  assert.equal(last().composing,true);
  f.composer.setPanel('stickers');
  assert.equal(last().composing,true);
  f.composer.setPanel(null);
  assert.equal(last().composing,false);
  f.media(true);
  assert.equal(last().composing,true);
  f.media(false);
  assert.equal(last().composing,false);
  const edit=(f,value)=>{f.input.value=value;f.input.events.input()};
  edit(f,'sent text');f.composer.forgetDraft();edit(f,'');
  assert.equal(f.timers.some(t=>t.delay===1200&&!t.cleared),false,'sending a draft is not cancelling it');
  edit(f,'secret');edit(f,'');
  edit(f,'replacement');
  assert.equal(f.timers.some(t=>t.delay===1200&&!t.cleared),false);
  edit(f,'');f.timers.findLast(t=>t.delay===1200&&!t.cleared).fn();
  assert.deepEqual({...last()},{composing:false,cancelled:true,client_id:'phone'});
  const detached=fixture({enabled:false});
  detached.composer.setPanel('plus');
  edit(detached,'secret');edit(detached,'');
  assert.deepEqual(detached.signals(),[]);
});

test('desktop pointer-down into either panel does not release waiting chat before click',async()=>{
  for(const id of ['composer-more','sticker-button']){
    const f=fixture(),button=f.$(id);
    f.document.activeElement=f.input;
    f.input.value='unsent draft';
    f.input.events.input();
    let cancelled=false;
    button.events.mousedown?.({button:0,preventDefault(){cancelled=true}});
    if(!cancelled){f.document.activeElement=null;f.input.blur()}
    await button.onclick();
    assert.equal(f.signals().at(-1).composing,true);assert(!f.signals().some(x=>!x.composing));
  }
});

test('a Windows caret stays composing after sending until the input is left',()=>{
  const f=fixture(), signals=()=>f.signals().map(x=>x.composing).filter((x,i,a)=>i===0||x!==a[i-1]);
  f.document.activeElement=f.input;
  f.input.events.focus();
  f.input.value='first part';
  f.input.events.input();
  f.composer.forgetDraft();
  f.input.value='';
  f.composer.sync();
  assert.deepEqual(signals(),[true],'Enter clears the text but leaves the caret active');
  let blurred=true;
  f.$('send').events.mousedown({button:0,preventDefault(){blurred=false}});
  assert.equal(blurred,false,'clicking Send must not take focus from the draft');
  f.$('composer-more').onclick();
  f.document.activeElement=null;
  f.input.blur();
  assert.deepEqual(signals(),[true],'leaving the caret for the plus panel still holds the model');
  f.document.click({composedPath:()=>[]});
  assert.deepEqual(signals(),[true,false]);
  f.document.activeElement=f.input;
  f.input.events.focus();
  f.document.hasFocus=()=>false;
  f.window.blur();
  assert.deepEqual(signals(),[true,false,true,false],'switching away releases the caret');
});

test('sticker panel stays open and each click is admitted in order after closing',async()=>{
  const calls=[];
  let release;
  const first=new Promise(resolve=>{release=resolve});
  const f=fixture({onSticker:async text=>{calls.push(text);if(calls.length===1)await first}});
  f.$('sticker-button').onclick();
  await new Promise(resolve=>setImmediate(resolve));
  const [one,two]=f.$('sticker-grid').kids;
  one.onclick();two.onclick();
  await Promise.resolve();
  assert.deepEqual(calls,['[表情包：pack/one]']);
  assert.equal(f.$('sticker-panel').hidden,false);
  f.document.click({composedPath:()=>[one,f.$('composer')]});
  assert.equal(f.$('sticker-panel').hidden,false,'rerendering a tapped control does not turn it into an outside click');
  f.document.click({composedPath:()=>[]});
  assert.equal(f.$('sticker-panel').hidden,true);
  assert.equal(f.signals().at(-1).composing,true,'already selected stickers are still being sent');
  release();
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(calls,['[表情包：pack/one]','[表情包：pack/two]']);
  assert.equal(f.signals().at(-1).composing,false);
});

test('an older catalog read cannot overwrite a saved sticker update',async()=>{
  const window={};
  vm.runInNewContext(source,{window});
  let release;
  const read=new Promise(resolve=>{release=resolve});
  const catalog=window.createVeilStickerCatalog(async (_path,body)=>{
    if(!body) await read;
    return {ok:true,json:async()=>({packs:[{name:body?'new':'old'}]})};
  });
  const loading=catalog.load();
  await catalog.write({action:'rename_pack'});
  release();
  assert.equal((await loading).packs[0].name,'new');
  assert.equal(catalog.current().packs[0].name,'new');
});
