(() => {
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
  const demoTracks = [
    {id:"demo-1",name:"Velvet Kick 808",owner:"Fibonaughti",price_sats:200,license:"PERSONAL LICENSE",category:"Drums",tone:"gold",symbol:"808"},
    {id:"demo-2",name:"Rain on the Window",owner:"Mira Sol",price_sats:150,license:"PERSONAL LICENSE",category:"Synths",tone:"violet",symbol:"雨"},
    {id:"demo-3",name:"Soft Focus Bass",owner:"Eastside Tone",price_sats:250,license:"PERSONAL LICENSE",category:"Bass",tone:"mint",symbol:"低"},
    {id:"demo-4",name:"Sunday Choir Chop",owner:"Nia Bloom",price_sats:300,license:"PERSONAL LICENSE",category:"Vocals",tone:"rose",symbol:"♪"},
    {id:"demo-5",name:"Glasshouse Pad",owner:"Fibonaughti",price_sats:120,license:"PERSONAL LICENSE",category:"Synths",tone:"blue",symbol:"氷"},
    {id:"demo-6",name:"Dusty Rim Loop",owner:"Tape Garden",price_sats:180,license:"PERSONAL LICENSE",category:"Drums",tone:"gold",symbol:"◌"}
  ];
  const state = {api:false,tracks:[],filter:"all",maker:"all",query:"",includeAi:true,sessionTimer:null,stream:null,selected:null,subscription:null,queue:[],queueIndex:0,peaks:null};
  const dialog = $("#purchase-dialog"), streamDialog = $("#stream-dialog");
  let toastTimer;
  function toast(message){const el=$("#toast");el.textContent=message;el.classList.add("show");clearTimeout(toastTimer);toastTimer=setTimeout(()=>el.classList.remove("show"),2400)}
  const pages=new Set(["discover","sessions","about","status"]);
  const nodePages=new Set(["sessions","about","status"]);
  function setView(view){const node=view==="node";document.documentElement.classList.toggle("view-node",node);document.documentElement.classList.toggle("view-listen",!node);const listenBtn=$("#view-listen"),nodeBtn=$("#view-node");if(listenBtn)listenBtn.setAttribute("aria-pressed",String(!node));if(nodeBtn)nodeBtn.setAttribute("aria-pressed",String(node));try{localStorage.setItem("satsfy.view",node?"node":"listen")}catch(_){}}
  function setPage(name){if(!pages.has(name))return;if(nodePages.has(name))setView("node");$$('.page').forEach(p=>p.classList.toggle('active',p.id===`page-${name}`));$$('.nav-link,.tab-link').forEach(b=>b.classList.toggle('active',b.dataset.page===name));if(location.hash!==`#${name}`)history.replaceState(null,"",`#${name}`);window.scrollTo({top:0,behavior:'smooth'});if(name==="status")loadStatus()}
  function toneFor(track){if(track.tone)return track.tone;const s=(track.category||track.name||"").toLowerCase();if(s.includes('bass'))return'mint';if(s.includes('vocal'))return'rose';if(s.includes('synth')||s.includes('pad'))return'violet';if(s.includes('drum')||s.includes('kick'))return'gold';return'blue'}
  function categoryFor(track){if(track.category)return track.category;const s=(track.name||"").toLowerCase();if(/kick|drum|rim|snare|hat|loop/.test(s))return'Drums';if(/bass|808/.test(s))return'Bass';if(/vocal|voice|choir/.test(s))return'Vocals';return'Synths'}
  function makerLabel(track){const maker=track.maker||"undeclared";if(maker==="ai")return"AI";if(maker==="human")return"HUMAN";if(maker==="hybrid")return"HYBRID";return"NOT STATED"}
  function activePass(){try{const saved=JSON.parse(localStorage.getItem("satsfy.pass")||"null");if(!saved||typeof saved.token!=="string"||!saved.token)return null;const expires=Number(saved.expires_at);if(!Number.isFinite(expires)||expires*1000<=Date.now())return null;return {token:saved.token,expires_at:expires}}catch{return null}}
  function savePass(token,expiresAt){localStorage.setItem("satsfy.pass",JSON.stringify({token,expires_at:expiresAt}))}
  function libraryItems(){try{const rows=JSON.parse(localStorage.getItem("satsfy.library")||"[]");return Array.isArray(rows)?rows.filter(row=>row&&typeof row==="object"):[]}catch{return []}}
  function rememberPurchase(entry){const rows=libraryItems().filter(row=>row.payment_hash!==entry.payment_hash||row.kind!==entry.kind);rows.unshift(entry);try{localStorage.setItem("satsfy.library",JSON.stringify(rows.slice(0,40)))}catch(_){}renderLibrary();renderTracks()}
  function ownedFor(track){return libraryItems().find(item=>item.kind==="stem"&&item.payment_hash&&String(item.stem_id)===String(track.id))||null}
  function renderLibrary(){const list=$("#library-list");if(!list)return;const rows=libraryItems();if(!rows.length){list.innerHTML='<div class="empty-state">Nothing saved in this browser yet. A paid stem, chunk, or pass shows up here.</div>';return}list.innerHTML=rows.map((item,index)=>{const expired=!item.expires_at||Number(item.expires_at)*1000<=Date.now();return `<div class="library-row"><span>${escapeHtml(item.name||"Sound")} · ${escapeHtml(item.kind||"stem")}${expired?" · link expired":""}</span><button class="button outline" type="button" data-library="${index}">${expired?"NEW LINK":"OPEN"}</button></div>`}).join("")}
  function renderQueue(){const el=$("#player-queue-count");if(el)el.textContent=state.queue.length?`${Math.min(state.queueIndex,Math.max(state.queue.length-1,0))+1}/${state.queue.length}`:""}
  function enqueue(track){state.queue.push(track);if(state.queue.length===1)state.queueIndex=0;renderQueue();toast("Added to the queue")}
  function playNext(){if(!state.queue.length){toast("The queue is empty");return}state.queueIndex=(state.queueIndex+1)%state.queue.length;const track=state.queue[state.queueIndex];selectTrack(track);renderQueue();if(activePass()&&track&&track.peerId==null&&!String(track.id).startsWith("demo-"))playSelected()}
  function decorativePeaks(text){const out=[];let h=2166136261;const s=String(text||"satsfy");for(let i=0;i<s.length;i++)h=Math.imul(h^s.charCodeAt(i),16777619);for(let i=0;i<48;i++){h=Math.imul(h^(i+1),16777619);out.push(0.25+((h>>>0)%70)/100)}return out}
  function drawWave(progress){const canvas=$("#player-wave");if(!canvas)return;const width=canvas.clientWidth||320;const height=36;const dpr=window.devicePixelRatio||1;canvas.width=Math.floor(width*dpr);canvas.height=Math.floor(height*dpr);const ctx=canvas.getContext("2d");if(!ctx)return;ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,width,height);const bars=state.peaks&&state.peaks.length?state.peaks:decorativePeaks($("#player-title")&&$("#player-title").textContent);const gap=2;const barW=Math.max(2,(width-gap*bars.length)/bars.length);bars.forEach((value,index)=>{const h=Math.max(2,value*(height-4));const x=index*(barW+gap);ctx.fillStyle=(index/bars.length)<=progress?"#f7931a":"#4a3a2c";ctx.fillRect(x,(height-h)/2,barW,h)})}
  async function loadPeaks(url){try{const response=await fetch(url,{cache:"no-store"});if(!response.ok)return;const bytes=await response.arrayBuffer();const context=new (window.AudioContext||window.webkitAudioContext)();const audio=await context.decodeAudioData(bytes.slice(0));const channel=audio.getChannelData(0);const bars=48;const size=Math.max(1,Math.floor(channel.length/bars));const peaks=[];for(let i=0;i<bars;i++){let peak=0;for(let j=0;j<size;j++){const sample=Math.abs(channel[i*size+j]||0);if(sample>peak)peak=sample}peaks.push(Math.min(1,peak))}state.peaks=peaks;if(context.close)context.close();drawWave(0)}catch(_){}}
  async function reissueItem(item){const path=item.kind==="pass"?"/api/passes/reissue":item.kind==="chunk"?"/api/stream-chunks/reissue":item.kind==="relay"?"/api/relay-downloads/reissue":"/api/downloads/reissue";const body=item.token?{token:item.token}:{payment_hash:item.payment_hash};const response=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json","Accept":"application/json"},body:JSON.stringify(body)});const data=await response.json();if(!response.ok)throw new Error(data.error||"Could not replace the link");const next={...item};if(data.token)next.token=data.token;if(data.download_url){next.url=new URL(data.download_url,location.href).href;next.token=String(data.download_url).split("/").pop()}if(data.chunk_url){next.url=new URL(data.chunk_url,location.href).href;next.token=String(data.chunk_url).split("/").pop()}if(data.download_expires_at)next.expires_at=data.download_expires_at;if(data.chunk_expires_at)next.expires_at=data.chunk_expires_at;if(data.expires_at)next.expires_at=data.expires_at;if(data.payment_hash)next.payment_hash=data.payment_hash;rememberPurchase(next);toast(item.kind==="pass"?"Pass link replaced. No new invoice.":"New link saved. No new invoice.");return next}
  function refreshPlayLabel(){const button=$("#player-play");if(!button)return;const track=state.selected;const local=track&&state.api&&track.peerId==null&&!String(track.id).startsWith("demo-");button.textContent=activePass()&&local?"PLAY":"PAY TO PLAY"}
  function renderPass(){const card=$("#pass-offer");if(!card)return;const offer=state.subscription;const pass=activePass();const offered=!!(offer&&offer.offered);if(!state.api||(!offered&&!pass)){card.hidden=true;return}card.hidden=false;const title=$("#pass-title"),copy=$("#pass-copy"),button=$("#subscribe-button");if(pass){const date=new Date(pass.expires_at*1000).toLocaleDateString(undefined,{year:"numeric",month:"short",day:"numeric"});if(title)title.textContent="Pass active";if(copy)copy.textContent=`Plays this node's published stems until ${date}. Pubkey collaborators were paid from that invoice. Get stem still buys one file.`;if(button){button.textContent=offered?"EXTEND PASS":"PASS ACTIVE";button.disabled=!offered}}else{if(title)title.textContent=`${offer.days} day pass`;if(copy)copy.textContent=`${Number(offer.price_sats).toLocaleString()} sats. One invoice plays this node's published stems until the pass ends. Pubkey collaborators share that payment. Songs on other nodes are not included.`;if(button){button.textContent="GET A PASS";button.disabled=false}}refreshPlayLabel()}
  function openSubscribe(){const offer=state.subscription;if(!state.api||!offer||!offer.offered){toast("This node is not offering a pass");return}$("#purchase-title").textContent="Pass for this node.";$("#purchase-detail").textContent=`${offer.days} days · ${Number(offer.price_sats).toLocaleString()} sats. Pubkey collaborators are paid from this invoice. The artist's share stays in this wallet.`;$("#purchase-body").innerHTML='<div class="invoice-status">Creating a Lightning invoice…</div>';dialog.showModal();fetch("/api/subscribe",{method:"POST",headers:{"Accept":"application/json"}}).then(async r=>{const data=await r.json();if(!r.ok)throw new Error(data.error||"Could not create invoice");return data}).then(data=>showInvoice(data)).catch(e=>showPurchaseError(e.message))}
  function playSelected(){const track=state.selected;if(!track)return;if(String(track.id).startsWith("demo-")){toast("Connect the Satsfy API to pay for a chunk");return}if(track.peerId!=null){toast("A pass plays this node's stems. Preview runs on the origin node.");return}const pass=activePass();const audio=$("#player-audio");if(pass&&state.api&&audio){audio.hidden=false;audio.dataset.stem=String(track.id);audio.src=`/api/passes/play/${encodeURIComponent(track.id)}/${encodeURIComponent(pass.token)}`;loadPeaks(audio.src);audio.play().catch(()=>toast("Press play on the audio bar"));return}if(audio){audio.pause();audio.hidden=true;audio.removeAttribute("src");delete audio.dataset.stem}if(state.api)openStream(track);else toast("Connect the Satsfy API to test paid previews")}
  function selectTrack(track){state.selected=track;state.peaks=null;const bar=$("#player-bar");if(!bar)return;bar.hidden=false;document.body.classList.add("player-open");$("#player-title").textContent=track.name;$("#player-artist").textContent=track.owner||"Independent artist";const note=track.maker_detail?` · ${track.maker_detail}`:"";$("#player-maker").textContent=`${makerLabel(track)}${note}`;$("#player-price").textContent=`${Number(track.total_sats??track.price_sats).toLocaleString()} sats`;const audio=$("#player-audio");if(audio&&audio.dataset.stem!==String(track.id)){audio.pause();audio.hidden=true;audio.removeAttribute("src");delete audio.dataset.stem}refreshPlayLabel();drawWave(0)}
  function renderTracks(){
    const list=state.tracks.filter(t=>{const category=categoryFor(t);const categoryOk=state.filter==='all'||category===state.filter;const maker=t.maker||"undeclared";const makerOk=state.maker==="all"||maker===state.maker;const aiOk=state.includeAi||maker==="human";const queryOk=!state.query||`${t.name} ${t.owner||''} ${category} ${makerLabel(t)}`.toLowerCase().includes(state.query.toLowerCase());return categoryOk&&makerOk&&aiOk&&queryOk});
    $("#catalog-count").textContent=`${list.length} SOUND${list.length===1?'':'S'}`;
    const grid=$("#track-grid");
    if(!list.length){const hidden=state.includeAi?"":" Only songs marked human are listed.";grid.innerHTML=`<div class="empty-state">No sounds match that search.${hidden} Try another title or category.</div>`;return}
    grid.innerHTML=list.map(t=>{const category=categoryFor(t),tone=toneFor(t),artist=(t.owner||'Independent artist');const demo=String(t.id).startsWith('demo-');const remote=t.peerId!=null;const playing=!!(activePass()&&!demo&&!remote);const owned=!demo&&ownedFor(t);return `<article class="track-card"><div class="cover-art" data-tone="${escapeHtml(tone)}"><span class="cover-tag">${escapeHtml(category.toUpperCase())} · ${remote?'RELAY':'STEM'}${owned?' · YOURS':''}</span><span class="cover-symbol">${escapeHtml(t.symbol||category.slice(0,2).toUpperCase())}</span><div class="cover-actions"><button class="round-action" data-action="preview" data-id="${escapeHtml(t.id)}" aria-label="Preview ${escapeHtml(t.name)}" title="Preview" ${remote?'disabled':''}>▶</button></div></div><div class="track-meta"><h3 class="track-title">${escapeHtml(t.name)}</h3><div class="artist-row"><span class="artist-avatar">${escapeHtml(artist.slice(0,1).toUpperCase())}</span>${escapeHtml(artist)}</div><div class="track-footer"><span class="maker-badge" data-maker="${escapeHtml(t.maker||'undeclared')}">${escapeHtml(makerLabel(t)+(t.claim_pubkey?` · CLAIM ${String(t.claim_pubkey).slice(0,8)}`:""))}</span><span class="license-tag">${escapeHtml(t.license||'LICENSE DETAILS WITH ARTIST')}</span><span class="price">${Number(t.total_sats ?? t.price_sats).toLocaleString()} sats</span></div><div class="track-actions"><button class="preview-btn" data-action="preview" data-id="${escapeHtml(t.id)}" ${remote?'disabled title="Preview runs on the origin node"':''}>${playing?'PLAY':'PAY PER CHUNK'}</button><button class="preview-btn" data-action="queue" data-id="${escapeHtml(t.id)}">QUEUE</button><button class="buy-btn" data-action="${owned?'reissue':'buy'}" data-id="${escapeHtml(t.id)}" ${demo?'disabled title="Connect the local API to enable payments"':''}>${owned?'NEW LINK':'GET STEM ↗'}</button></div></div></article>`}).join('');
  }
  function setMode(live){state.api=live;const pill=$("#mode-pill");pill.classList.toggle('demo',!live);const long=pill.querySelector('.pill-long');const short=pill.querySelector('.pill-short');if(long)long.textContent=live?'API CONNECTED':'DEMO MODE';if(short)short.textContent=live?'LIVE':'DEMO';$("#connection-banner").hidden=live;const lightning=$("#lightning-state");if(lightning&&!lightning.dataset.live)lightning.textContent=live?'API READY · NODE REQUIRED FOR PAYMENTS':'NODE NOT CONNECTED';}
  function fillArtist(network){
    const node=network.node||{};
    const lightning=$("#lightning-state");
    if(lightning){lightning.dataset.live="1";lightning.textContent=`${node.name||"Node"} · ${Number(node.fee_sats||0)} sats per sale`;}
    const peers=$("#peer-list");
    if(peers){
      const rows=network.peers||[];
      peers.innerHTML=rows.length?rows.map(peer=>`<li>${escapeHtml(peer.base_url)} · ${escapeHtml(peer.error||peer.name||"peer")}</li>`).join(""):"<li>No peers yet. Add one from the terminal.</li>";
    }
    loadNostr();
    fetch("/api/fees",{headers:{"Accept":"application/json"},cache:"no-store"}).then(async response=>{
      if(!response.ok)return;
      const fees=await response.json();
      const total=$("#fee-total");
      if(total){const held=Math.floor(Number(fees.held_msat||0)/1000);const share=fees.public_url?`Share ${fees.public_url}.`:"This page is on this computer. Put HTTPS in front, then set --public-url.";const room=Number.isFinite(Number(fees.receivable_sats))?` This node can receive ${Number(fees.receivable_sats).toLocaleString()} sats.`:"";total.textContent=`${Math.floor(Number(fees.total_msat||0)/1000)} sats kept by this node. ${held?`${held} sats held for collaborators until those keysends complete. `:""}${share}${room}`}
    }).catch(()=>{});
  }
  function tracksFromNetwork(data){
    const local=(Array.isArray(data.stems)?data.stems:[]).map(track=>({...track,owner:track.owner||"Independent artist"}));
    const remote=[];
    for(const peer of data.peers||[]){
      for(const stem of peer.stems||[]){
        remote.push({...stem,id:`peer-${peer.id}-${stem.id}`,peerId:peer.id,originId:stem.id,owner:stem.owner||peer.name||"Peer",license:stem.license||"RELAYED STEM"});
      }
    }
    return local.concat(remote);
  }
  async function loadCatalog(){
    try{
      const response=await fetch("/api/network",{headers:{"Accept":"application/json"},cache:"no-store"});
      if(!response.ok)throw new Error("API unavailable");
      const data=await response.json();
      if(!Array.isArray(data.stems))throw new Error("Invalid catalog response");
      state.tracks=tracksFromNetwork(data);
      state.subscription=(data.node&&data.node.subscription)||null;
      setMode(true);
      fillArtist(data);
    }catch(_){
      try{
        const response=await fetch("/api/stems",{headers:{"Accept":"application/json"},cache:"no-store"});
        if(!response.ok)throw new Error("API unavailable");
        const data=await response.json();
        if(!Array.isArray(data.stems))throw new Error("Invalid catalog response");
        state.tracks=data.stems.map(track=>({...track,owner:track.owner||"Independent artist"}));
        setMode(true);
        state.subscription=null;
        try{
          const nodeResponse=await fetch("/api/node",{headers:{"Accept":"application/json"},cache:"no-store"});
          if(nodeResponse.ok){const node=await nodeResponse.json();state.subscription=node.subscription||null}
        }catch(___){}
        loadNostr();
      }catch(__){state.tracks=demoTracks;state.subscription=null;setMode(false);fillNostr(null)}
    }
    renderTracks();
    renderPass();
    renderLibrary();
    fetch("/api/directory",{headers:{"Accept":"application/json"},cache:"no-store"}).then(async response=>{if(!response.ok)throw new Error("quiet");return response.json()}).then(body=>renderDirectory(Array.isArray(body.notes)?body.notes:[])).catch(()=>renderDirectory([]));
  }
  function renderDirectory(notes){const section=$("#directory"),list=$("#directory-list");if(!section||!list)return;if(!notes.length){section.hidden=true;list.innerHTML="";return}section.hidden=false;list.innerHTML=notes.map(note=>`<li><b>${escapeHtml(note.name)}</b> ${Number(note.price_sats||0).toLocaleString()} sats · ${escapeHtml(note.maker||"undeclared")} · ${escapeHtml(String(note.sha256||"").slice(0,12))}</li>`).join("")}
  function fillNostr(data){
    const label=$("#nostr-state"), detail=$("#nostr-detail"), pill=$("#nostr-pill");
    if(!data){
      if(label) label.textContent="STARTS WITH THE NODE";
      if(detail) detail.textContent="Open this page from a running Satsfy node to see the NAK public key and relay status.";
      if(pill) pill.hidden=true;
      return;
    }
    const reached=(data.relays||[]).filter(relay=>relay.reachable);
    let text="NOSTR NOT CONNECTED";
    if(data.connected) text=`NOSTR CONNECTED · ${reached.length} RELAY${reached.length===1?"":"S"}`;
    else if(data.pubkey) text="SIGNER READY · RELAYS QUIET";
    else if(!data.nak) text="NAK IS NOT INSTALLED";
    else if(!data.signer) text="SET NOSTR_SECRET_KEY";
    if(label) label.textContent=text;
    if(detail){
      const pub=data.pubkey?`${data.pubkey.slice(0,8)}…${data.pubkey.slice(-4)}`:"no public key yet";
      const lines=(data.relays||[]).map(relay=>`${relay.reachable?"●":"○"} ${relay.url}`).join(" · ");
      detail.textContent=`${data.detail||""} ${pub}. ${lines}`.trim();
    }
    if(pill){
      pill.hidden=!data.connected;
      const name=pill.querySelector("span");
      if(name) name.textContent=data.connected?`NOSTR ${reached.length}`:"NOSTR";
    }
  }
  function loadNostr(){
    const label=$("#nostr-state");
    if(label && !label.dataset.live) label.textContent="CHECKING NOSTR";
    fetch("/api/nostr",{headers:{"Accept":"application/json"},cache:"no-store"})
      .then(async response=>{if(!response.ok)throw new Error("Nostr status unavailable");return response.json()})
      .then(data=>{if(label) label.dataset.live="1";fillNostr(data)})
      .catch(()=>fillNostr(null));
  }
  function fillList(id, rows, render){
    const list=$(id);
    if(!list) return;
    list.innerHTML=rows.length?rows.map(render).join(""):"<li>None listed in this copy.</li>";
  }
  function fillStatus(data, nostr){
    const title=$("#status-node-title"), copy=$("#status-node-copy"), audit=$("#status-audit-copy"), hash=$("#status-hash"), nostrLine=$("#status-nostr");
    if(!data){
      if(title) title.textContent="This page is not being served by a Satsfy node.";
      if(copy) copy.textContent="Open it from a running node to see whether Lightning answered, and to compare the STATUS.txt hash.";
      if(audit) audit.textContent="No hash is available until the node serves this page.";
      if(hash) hash.textContent="";
      if(nostrLine) nostrLine.textContent="";
      ["#status-security","#status-upgrades"].forEach(id=>{const list=$(id);if(list)list.innerHTML="";});
      return;
    }
    const node=data.node||{}, lightning=data.lightning||{}, auditBody=data.audit||{};
    const lightningLine=lightning.reachable
      ? `Lightning answered. ${lightning.alias||"node"} on ${lightning.network||node.network||"bitcoin"}${lightning.blockheight!=null?`, block ${lightning.blockheight}`:""}.`
      : "This process is up. Core Lightning did not answer getinfo.";
    if(title) title.textContent=`${node.name||"Satsfy"} is running.`;
    if(copy) copy.textContent=`${lightningLine} Fee ${Number(node.fee_sats||0)} sats. Network ${node.network||"bitcoin"}.`;
    if(audit) audit.textContent=auditBody.signed?"This copy carries a separate signature.":"This file has no separate signature. Compare this hash with a STATUS.txt you already trust.";
    if(hash) hash.textContent=auditBody.sha256||"";
    const relay=nostr||data.nostr||null;
    if(nostrLine) nostrLine.textContent=relay&&relay.detail?relay.detail:(relay&&relay.connected?"Nostr relay check connected.":"Nostr relay check has not run yet.");
    fillList("#status-security", data.security_updates||[], item=>`<li><b>${escapeHtml(item.date)}</b> ${escapeHtml(item.id)}. ${escapeHtml(item.summary)}</li>`);
    fillList("#status-upgrades", data.app_upgrades||[], item=>`<li><b>${escapeHtml(item.version)}</b> ${escapeHtml(item.date)}. ${escapeHtml(item.summary)}</li>`);
  }
  function loadStatus(){
    const title=$("#status-node-title");
    if(title && !title.dataset.live) title.textContent="Checking this node.";
    const statusFetch=fetch("/api/status",{headers:{"Accept":"application/json"},cache:"no-store"}).then(async response=>{if(!response.ok)throw new Error("Status unavailable");return response.json()});
    const nostrFetch=fetch("/api/nostr",{headers:{"Accept":"application/json"},cache:"no-store"}).then(async response=>{if(!response.ok)throw new Error("Nostr status unavailable");return response.json()}).catch(()=>null);
    Promise.all([statusFetch, nostrFetch]).then(([data, nostr])=>{
      if(title) title.dataset.live="1";
      fillStatus(data, nostr);
      if(nostr) fillNostr(nostr);
    }).catch(()=>fillStatus(null, null));
  }
  function trackById(id){return state.tracks.find(t=>String(t.id)===String(id))}
  function showPurchaseError(message){$("#purchase-body").innerHTML=`<div class="invoice-status error">${escapeHtml(message)}</div>`}
  function openPurchase(track){
    $("#purchase-title").textContent=`Get ${track.name}.`;
    $("#purchase-detail").textContent=`${track.owner||'Independent artist'} · ${track.total_sats ?? track.price_sats} sats · ${track.license||'Review license details with the artist.'}`;
    $("#purchase-body").innerHTML='<div class="invoice-status">Creating a Lightning invoice…</div>';
    dialog.showModal();
    const invoiceUrl=track.peerId!=null?`/api/network/peers/${encodeURIComponent(track.peerId)}/stems/${encodeURIComponent(track.originId)}/invoice`:`/api/stems/${encodeURIComponent(track.id)}/invoice`;
    fetch(invoiceUrl,{method:'POST',headers:{'Accept':'application/json'}})
      .then(async r=>{const data=await r.json();if(!r.ok)throw new Error(data.error||'Could not create invoice');return data})
      .then(data=>showInvoice(data))
      .catch(e=>showPurchaseError(e.message));
  }
  function showInvoice(data){
    const body=$("#purchase-body");body.innerHTML=`<div class="invoice-box"><span class="invoice-label">BOLT11 LIGHTNING INVOICE</span><code class="invoice-text">${escapeHtml(data.bolt11)}</code><div class="invoice-actions"><button id="copy-invoice">COPY INVOICE</button><button id="check-payment">CHECK PAYMENT</button></div><div id="invoice-status" class="invoice-status">Waiting for payment…</div></div><div id="download-area"></div><p class="modal-note">${data.kind==="pass"?"The pass starts after Core Lightning reports this invoice as paid. It plays this node's published stems until it ends.":"The file download unlocks after Core Lightning reports this invoice as paid."}</p>`;
    $("#copy-invoice").addEventListener('click',async()=>{try{await navigator.clipboard.writeText(data.bolt11);toast('Invoice copied')}catch{toast('Select and copy the invoice text')}});
    let refundWired=false;
    const check=async()=>{try{const url=new URL(data.status_url,location.href);const r=await fetch(url,{cache:'no-store'});const d=await r.json();if(!r.ok)throw new Error(d.error||'Could not check invoice');const status=$("#invoice-status");if(d.recovery==='refunded'){clearInterval(timer);status.textContent='Refund sent to the invoice you provided.';status.classList.add('paid');return}if(d.recovery==='held'){status.textContent=d.error||'Payment is held. The origin node was not paid.';status.classList.add('error');if(!refundWired){refundWired=true;$("#download-area").innerHTML='<label class="field-label" for="refund-bolt11">REFUND INVOICE</label><textarea id="refund-bolt11" class="field textarea" placeholder="Paste a BOLT11 invoice for the full amount you paid"></textarea><button id="send-refund" class="button primary" type="button">REQUEST REFUND</button>';$("#send-refund").addEventListener('click',async()=>{const bolt11=$("#refund-bolt11").value.trim();if(!bolt11||!d.refund_url){status.textContent='Paste the refund invoice first.';return}try{const refundUrl=new URL(d.refund_url,location.href);const response=await fetch(refundUrl,{method:'POST',headers:{'Content-Type':'application/json','Accept':'application/json'},body:JSON.stringify({bolt11})});const body=await response.json();if(!response.ok)throw new Error(body.error||'Refund failed');if(body.recovery==='refunded'){clearInterval(timer);status.textContent='Refund sent.';status.classList.add('paid')}}catch(error){status.textContent=error.message}})}return}if(d.kind==='pass'){if(d.status==='paid'&&d.expired){clearInterval(timer);status.textContent='This pass has ended.';status.classList.add('error');return}if(d.status==='paid'&&d.token){clearInterval(timer);savePass(d.token,d.expires_at);rememberPurchase({kind:"pass",name:"Pass",payment_hash:d.payment_hash||data.payment_hash,token:d.token,url:"",expires_at:d.expires_at,stem_id:null});status.textContent='Pass is active. Pick a stem on this node and press play.';status.classList.add('paid');const note=body.querySelector('.modal-note');if(note)note.textContent='The pass plays published stems on this node until it ends. Get stem still buys one file. A browser can save what it plays.';renderPass();refreshPlayLabel();return}status.classList.remove('error');status.textContent=d.status==='paid'?'Payment confirmed.':'Waiting for the pass payment…';status.classList.toggle('paid',d.status==='paid');return}status.classList.remove('error');status.textContent=d.status==='paid'?'Payment confirmed. Your download is ready.':`Invoice status: ${d.status}`;status.classList.toggle('paid',d.status==='paid');if(d.status==='paid'&&d.download_url){clearInterval(timer);const link=new URL(d.download_url,location.href).href;const kind=String(d.download_url).includes("relay-downloads")?"relay":"stem";rememberPurchase({kind,name:state.selected?state.selected.name:"Stem",payment_hash:d.payment_hash||data.payment_hash,token:String(d.download_url).split("/").pop(),url:link,expires_at:d.download_expires_at,stem_id:state.selected?state.selected.id:null});$("#download-area").innerHTML=`<a class="download-link" href="${escapeHtml(link)}">DOWNLOAD YOUR STEM ↓</a><p class="modal-note">This link expires. Your library can replace it from this payment. That does not create a new invoice.</p>`}}catch(e){$("#invoice-status").textContent=e.message}};
    $("#check-payment").addEventListener('click',check);const timer=setInterval(check,3500);dialog.addEventListener('close',()=>clearInterval(timer),{once:true});
  }
  function openStream(track){
    $("#stream-title").textContent=`Preview ${track.name}.`;
    const body=$("#stream-body");body.innerHTML='<div class="invoice-status">Starting a paid preview…</div>';streamDialog.showModal();
    fetch(`/api/stems/${encodeURIComponent(track.id)}/stream`,{method:'POST',headers:{'Accept':'application/json'}})
      .then(async r=>{const data=await r.json();if(!r.ok)throw new Error(data.error||'Could not start preview');return data})
      .then(data=>{state.stream={token:data.stream_token,chunkIndex:data.chunk_index||0,paymentHash:data.payment_hash,dialog:streamDialog};showStreamInvoice(data)})
      .catch(e=>{body.innerHTML=`<div class="invoice-status error">${escapeHtml(e.message)}</div><p class="modal-note">Paid preview needs the Satsfy API, Core Lightning, and ffmpeg.</p>`});
  }
  let streamPoll=null;
  function showStreamInvoice(data){
    clearInterval(streamPoll);const body=$("#stream-body");body.innerHTML=`<div class="invoice-box"><span class="invoice-label">CHUNK ${Number(data.chunk_index)+1} · ${Number(data.chunk_price_sats||10)} SATS</span><code class="invoice-text">${escapeHtml(data.bolt11||'Invoice will appear after restart')}</code><div class="invoice-actions"><button id="copy-stream-invoice">COPY INVOICE</button><button id="poll-stream">CHECK STATUS</button></div><div id="stream-status" class="invoice-status">Pay this invoice to unlock the next ${Number(data.chunk_seconds||10)} seconds.</div><div id="stream-result"></div></div><p class="modal-note">Each chunk uses its own ordinary Lightning invoice. No hold invoice is used.</p>`;
    $("#copy-stream-invoice").addEventListener('click',async()=>{try{await navigator.clipboard.writeText(data.bolt11);toast('Invoice copied')}catch{toast('Select and copy the invoice text')}});
    const poll=async()=>{try{const r=await fetch('/api/streams/status',{headers:{'Authorization':`Bearer ${state.stream.token}`},cache:'no-store'});const d=await r.json();if(!r.ok)throw new Error(d.error||'Could not check stream');if(d.status==='paid'){clearInterval(streamPoll);$("#stream-status").textContent=`Chunk ${Number(d.chunk_index)+1} is ready.`;const url=new URL(d.chunk_url,location.href).href;rememberPurchase({kind:"chunk",name:state.selected?state.selected.name:"Preview",payment_hash:state.stream&&state.stream.paymentHash,token:String(d.chunk_url).split("/").pop(),url,expires_at:d.chunk_expires_at,stem_id:state.selected?state.selected.id:null});const audio=$("#player-audio");if(audio){audio.hidden=false;audio.src=url;loadPeaks(url)}drawWave(0);$("#stream-result").innerHTML=`<audio class="audio-player" controls src="${escapeHtml(url)}"></audio><button id="next-chunk" class="button primary" style="margin-top:10px">${d.can_continue?'REQUEST NEXT CHUNK':'FINISH STREAM'} <span>↗</span></button>`;$("#next-chunk").addEventListener('click',requestNextChunk)}else{$("#stream-status").textContent=d.status==='expired'?'Invoice expired. Request another chunk to retry.':'Waiting for payment…'}}catch(e){$("#stream-status").textContent=e.message;$("#stream-status").classList.add('error')}};
    $("#poll-stream").addEventListener('click',poll);streamPoll=setInterval(poll,3500);
  }
  async function requestNextChunk(){
    if(!state.stream)return;clearInterval(streamPoll);const status=$("#stream-status");status.textContent='Creating the next chunk invoice…';
    try{const r=await fetch('/api/streams/next',{method:'POST',headers:{'Authorization':`Bearer ${state.stream.token}`,'Accept':'application/json'}});const d=await r.json();if(!r.ok)throw new Error(d.error||'Could not request the next chunk');if(d.status==='finished'){status.textContent='Preview complete. Thanks for listening.';return}state.stream.chunkIndex=d.chunk_index;if(d.payment_hash)state.stream.paymentHash=d.payment_hash;showStreamInvoice(d)}catch(e){status.textContent=e.message;status.classList.add('error')}
  }
  async function sendSessionRequest(){
    const id=$("#session-id").value.trim(),token=$("#session-token").value.trim(),request=$("#session-request").value.trim(),requester=$("#session-requester").value.trim()||'Anonymous',result=$("#session-result");
    result.classList.remove('error');if(!/^\d+$/.test(id)||!token||!request){result.textContent='Enter the session number, listener token, and request.';result.classList.add('error');return}
    const button=$("#send-request");button.disabled=true;button.textContent='SENDING…';
    try{const r=await fetch(`/api/sessions/${encodeURIComponent(id)}/requests`,{method:'POST',headers:{'Authorization':`Bearer ${token}`,'Content-Type':'application/json','Accept':'application/json'},body:JSON.stringify({requester,request})});const d=await r.json();if(!r.ok)throw new Error(d.error||'Request could not be sent');result.textContent=`Request #${d.request_id} is in the producer’s queue.`;$("#session-request").value=''}catch(e){result.textContent=e.message;result.classList.add('error')}finally{button.disabled=false;button.innerHTML='SEND REQUEST <span>↗</span>'}
  }
  function wire(){
    $$('.nav-link,[data-page]').forEach(button=>button.addEventListener('click',()=>setPage(button.dataset.page)));
    const listenButton=$("#view-listen"),nodeButton=$("#view-node");
    if(listenButton)listenButton.addEventListener("click",()=>{setView("listen");setPage("discover")});
    if(nodeButton)nodeButton.addEventListener("click",()=>{setView("node");if(!nodePages.has(location.hash.slice(1)))setPage("about")});
    setView(document.documentElement.classList.contains("view-node")?"node":"listen");
    $("#filters").addEventListener('click',e=>{const btn=e.target.closest('[data-filter]');if(!btn)return;state.filter=btn.dataset.filter;$$('#filters .filter').forEach(x=>x.classList.toggle('active',x===btn));renderTracks()});
    $("#maker-filters").addEventListener('click',e=>{const btn=e.target.closest('[data-maker]');if(!btn||btn.disabled)return;state.maker=btn.dataset.maker;$$('#maker-filters .filter').forEach(x=>x.classList.toggle('active',x===btn));renderTracks()});
    $("#search-input").addEventListener('input',e=>{state.query=e.target.value;renderTracks()});
    const includeBox=$("#include-ai");
    function rememberIncludeAi(on){try{localStorage.setItem("satsfy.includeAi",on?"1":"0")}catch(_){}}
    function applyIncludeAi(){const on=!includeBox||includeBox.checked;state.includeAi=on;$$("#maker-filters [data-maker]").forEach(btn=>{const blocked=!on&&btn.dataset.maker!=="all"&&btn.dataset.maker!=="human";btn.disabled=blocked});if(!on&&state.maker!=="all"&&state.maker!=="human"){state.maker="all";$$("#maker-filters .filter").forEach(x=>x.classList.toggle("active",x.dataset.maker==="all"))}}
    if(includeBox){try{includeBox.checked=localStorage.getItem("satsfy.includeAi")!=="0"}catch(_){includeBox.checked=true}includeBox.addEventListener("change",()=>{rememberIncludeAi(includeBox.checked);applyIncludeAi();renderTracks()})}
    applyIncludeAi();
    $("#track-grid").addEventListener('click',e=>{const button=e.target.closest('[data-action]');const card=e.target.closest('.track-card');if(card&&!button){const id=card.querySelector('[data-id]')?.dataset.id;const track=id&&trackById(id);if(track)selectTrack(track);return}if(!button)return;const track=trackById(button.dataset.id);if(!track)return;selectTrack(track);if(button.dataset.action==='buy')openPurchase(track);else if(button.dataset.action==='queue')enqueue(track);else if(button.dataset.action==='reissue'){const item=ownedFor(track);if(item)reissueItem(item).catch(error=>toast(error.message));else openPurchase(track)}else playSelected()});
    $("#player-play").addEventListener('click',playSelected);
    const queueButton=$("#player-queue");if(queueButton)queueButton.addEventListener("click",()=>{if(state.selected)enqueue(state.selected)});
    const nextButton=$("#player-next");if(nextButton)nextButton.addEventListener("click",playNext);
    const libraryToggle=$("#library-toggle");if(libraryToggle)libraryToggle.addEventListener("click",()=>{const list=$("#library-list");if(!list)return;list.hidden=!list.hidden;libraryToggle.textContent=list.hidden?"SHOW LIBRARY":"HIDE LIBRARY";renderLibrary()});
    const libraryList=$("#library-list");if(libraryList)libraryList.addEventListener("click",event=>{const button=event.target.closest("[data-library]");if(!button)return;const item=libraryItems()[Number(button.dataset.library)];if(!item)return;const expired=!item.expires_at||Number(item.expires_at)*1000<=Date.now();if(!expired&&item.kind==="pass"){toast("Pass is saved. Press play on a stem from this node.");return}if(!expired&&item.url){window.location.href=item.url;return}reissueItem(item).catch(error=>toast(error.message))});
    const wave=$("#player-wave");if(wave)wave.addEventListener("pointerdown",event=>{const audio=$("#player-audio");const rect=wave.getBoundingClientRect();const ratio=rect.width?Math.min(1,Math.max(0,(event.clientX-rect.left)/rect.width)):0;if(audio&&audio.duration&&Number.isFinite(audio.duration))audio.currentTime=ratio*audio.duration;drawWave(ratio)});
    const subscribe=$("#subscribe-button");if(subscribe)subscribe.addEventListener('click',openSubscribe);
    const playerAudio=$("#player-audio");if(playerAudio){playerAudio.addEventListener('error',()=>{if(activePass())toast("This stem did not play. The pass may have ended, or the file is unavailable.")});playerAudio.addEventListener("timeupdate",()=>{if(playerAudio.duration&&Number.isFinite(playerAudio.duration))drawWave(playerAudio.currentTime/playerAudio.duration)});playerAudio.addEventListener("ended",()=>{if(state.queue.length>1)playNext()});playerAudio.addEventListener("loadeddata",()=>{if(playerAudio.src)loadPeaks(playerAudio.src)})}
    $("#player-buy").addEventListener('click',()=>{const track=state.selected;if(!track)return;if(String(track.id).startsWith('demo-')){toast('Connect the local API to enable payments');return}openPurchase(track)});
    $("#retry-connect").addEventListener('click',loadCatalog);$("#send-request").addEventListener('click',sendSessionRequest);
    const copyInstall=$("#copy-install");
    if(copyInstall)copyInstall.addEventListener('click',async()=>{const line=($("#install-line")?.textContent||"").trim();try{await navigator.clipboard.writeText(line);toast('Line copied')}catch{toast('Select the line and copy it')}});
    window.addEventListener('keydown',e=>{if(e.key==='/'&&!/INPUT|TEXTAREA/.test(document.activeElement.tagName)){e.preventDefault();$("#search-input").focus()}if(e.key==='Escape'){clearInterval(streamPoll)}});
    dialog.addEventListener('close',()=>clearInterval(streamPoll));streamDialog.addEventListener('close',()=>{clearInterval(streamPoll);state.stream=null});
  }
  wire();loadCatalog();loadStatus();
  window.addEventListener("hashchange",()=>{const name=location.hash.slice(1);if(pages.has(name))setPage(name)});
  if(pages.has(location.hash.slice(1)))setPage(location.hash.slice(1));
})();
