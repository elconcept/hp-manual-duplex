"use strict";
const $ = id => document.getElementById(id);
const state = {docs:[],packet:null,device:null,settings:null,busy:false,theme:"light"};
const esc = value => String(value).replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
const number = n => new Intl.NumberFormat("pl-PL").format(n);
let toastTimer;
function notify(text,error=false) {
 const el=$("toast");el.textContent=String(text);el.classList.toggle("error",error);el.hidden=false;
 clearTimeout(toastTimer);toastTimer=setTimeout(()=>{el.hidden=true},error?6500:4400);
}
async function api(path,options={}) {
 const r=await fetch(path,{credentials:"include",cache:"no-store",...options});
 if(!r.ok) {
   let message="HTTP "+r.status;
   try {const j=await r.json();message=typeof j.detail==="string"?j.detail:JSON.stringify(j.detail||j);}
   catch(e){}
   throw new Error(message);
 }
 return r.json();
}
const jsonOpts = (value,method="POST") => ({method,headers:{"Content-Type":"application/json"},body:JSON.stringify(value)});
function setBusy(x) {
 state.busy=x;
 $("prepare").disabled=x||!state.docs.length;
 $("addRepo").disabled=x;
 $("saveDefaults").disabled=x;
 $("print").disabled=x||!state.packet||!state.device?.physical_print_enabled||state.packet.status!=="prepared";
}
async function run(fn) {
 if(state.busy)return;
 setBusy(true);
 try{await fn();}
 catch(e){console.error(e);notify(e.message||"Błąd operacji",true);}
 finally{setBusy(false);}
}
function optionValues(){
 const copies=Number($("copies").value);
 if(!Number.isInteger(copies)||copies<1||copies>20)throw new Error("Liczba egzemplarzy musi wynosić 1–20.");
 return {duplex:$("duplexMode").value==="true",binding:$("binding").value,
         tray:$("tray").value,dpi:Number($("dpi").value),copies,paper:"A4"};
}
function applyOptions(o){
 if(!o)return;
 $("duplexMode").value=String(o.duplex);
 $("binding").value=o.binding;
 $("tray").value=o.tray;
 $("dpi").value=String(o.dpi);
 $("copies").value=String(o.copies);
}
async function printer(){
 try{
  const p=await api("/v1/auto/printer");state.device=p;
  const label=p.ready?"GOTOWY":(p.status||"BRAK DANYCH");
  $("printerStatus").textContent=label+" · SNMP "+(p.snmp==="ok"?"aktywne":"niedostępne");
  $("printerStatus").classList.toggle("bad",!p.ready);
  $("pageCounter").textContent=typeof p.pages_total==="number"?number(p.pages_total):"—";
  $("duplexStatus").textContent=p.duplex_installed?"Włączony":"Wyłączony";
  $("duplexCounter").textContent=typeof p.duplex_pages_total==="number"?number(p.duplex_pages_total)+" stron duplex":"stan z EWS";
  $("print").disabled=!(p.ready&&p.physical_print_enabled&&state.packet?.status==="prepared");
  $("print").textContent=p.physical_print_enabled?"Drukuj zatwierdzony komplet":"Druk zablokowany";
 }catch(e){
  $("printerStatus").textContent="Brak połączenia z serwerem";
  $("printerStatus").classList.add("bad");
 }
}
function parseBoundaries(text,count){
 const t=text.trim();
 if(!t)return [];
 if(!/^\d+(?:\s*,\s*\d+)*$/.test(t))throw new Error("Granice dokumentów wpisz jako numery stron, np. 3, 7, 11.");
 const a=t.split(",").map(v=>Number(v.trim()));
 if(a.some((v,i)=>v<1||v>=count||(i>0&&v<=a[i-1])))
    throw new Error("Granice muszą być rosnące, unikalne i poprzedzać ostatnią stronę pliku.");
 return a;
}
function setModified(){
 state.packet=null;
 $("download").hidden=true;
 $("print").hidden=true;
 $("jobNotice").hidden=true;
 renderPreview();
}
async function upload(files){
 if(!files?.length)return;
 for(const file of Array.from(files)){
  if(!file.name.toLowerCase().endsWith(".pdf"))throw new Error("Obsługiwany jest wyłącznie format PDF.");
  if(file.size>50*1024*1024)throw new Error("Pojedynczy PDF nie może przekraczać 50 MB.");
  const form=new FormData();form.append("file",file,file.name);
  const x=await api("/v1/files",{method:"POST",body:form});
  const key="upload:"+x.file_id;
  const info=await api("/v1/auto/source?key="+encodeURIComponent(key));
  state.docs.push({source:key,name:file.name,pages:info.pages,boundaryText:""});
 }
 renderFiles();setModified();
 notify("Dodano dokumenty do pakietu. Granice i kolejność można zmienić.");
}
async function addRepo(){
 const source=$("repoPath").value.trim();
 if(!source)throw new Error("Podaj ścieżkę do PDF w repozytorium.");
 const info=await api("/v1/auto/source?key="+encodeURIComponent(source));
 state.docs.push({source,name:info.name,pages:info.pages,boundaryText:""});
 $("repoPath").value="";
 renderFiles();setModified();
}
function renderFiles(){
 $("docBadge").textContent=state.docs.length+" plików";
 const container=$("fileList");
 if(!state.docs.length){container.innerHTML="";return;}
 container.innerHTML=state.docs.map((file,i)=>
  '<div class="file-item" data-index="'+i+'">'+
  '<div class="file-tag">PDF</div><div class="file-copy">'+
  '<strong title="'+esc(file.name)+'">'+esc(file.name)+'</strong>'+
  '<small>'+number(file.pages)+' stron · '+(file.source.startsWith("legal:")?"repozytorium NAS":"przesłany plik")+'</small>'+
  '<label>Granica po stronie (np. 3, 8; puste = jeden dokument)'+
  '<input data-boundary-index="'+i+'" type="text" value="'+esc(file.boundaryText)+'" placeholder="np. 3, 8" aria-label="Granice dokumentów"></label>'+
  '<div class="file-actions">'+
  '<button type="button" data-move-up="'+i+'" class="flat-button" '+(i===0?"disabled":"")+'>↑ Wyżej</button>'+
  '<button type="button" data-move-down="'+i+'" class="flat-button" '+(i===state.docs.length-1?"disabled":"")+'>↓ Niżej</button></div>'+
  '</div><button type="button" data-remove="'+i+'" class="remove-file" aria-label="Usuń dokument" title="Usuń">×</button></div>'
 ).join("");
}
function buildLocal(){
 let pages=[],blanks=0,sections=0;
 const opts=optionValues();
 for(let copy=1;copy<=opts.copies;copy++){
  for(const doc of state.docs){
   const boundaries=parseBoundaries(doc.boundaryText,doc.pages);
   const stops=new Set(boundaries.concat([doc.pages]));
   for(let p=1;p<=doc.pages;p++){
    pages.push({source:doc.source,name:doc.name,sourcePage:p,blank:false,copy});
    if(stops.has(p)){
     sections++;
     if(opts.duplex&&pages.length%2){
      pages.push({source:doc.source,name:doc.name,sourcePage:null,blank:true,copy});
      blanks++;
     }
    }
   }
  }
 }
 return {pages,blanks,sections,options:opts,sheets:opts.duplex?Math.ceil(pages.length/2):pages.length};
}
function thumb(page){
 if(!page||page.blank||!page.source.startsWith("upload:"))return "";
 const id=page.source.split(":")[1];
 if(!/^[a-f0-9]{32}$/.test(id))return "";
 return '/v1/planner/files/'+id+'/pages/'+page.sourcePage+'.png';
}
function face(page,label){
 const empty=!page||page.blank;
 const title=empty?"Pusta strona":("Strona "+page.sourcePage);
 const name=empty?(page?"Oddziela dokumenty":"Niezadrukowany rewers"):page.name;
 const pic=thumb(page);
 return '<div class="face"><label>'+label+'</label><div class="paper'+(empty?' blank':'')+'">'+
    (pic?'<img alt="'+esc(title)+'" loading="lazy" src="'+pic+'">':
     '<strong>'+esc(title)+'</strong><small>'+esc(name)+'</small>')+
    '</div></div>';
}
function drawPages(planned){
 const opts=planned.options;
 const pages=planned.pages;
 const limit=20;
 let html="";
 for(let i=0,physical=1;i<pages.length&&physical<=limit;physical++){
  const front=pages[i]||null;
  const back=opts.duplex?(pages[i+1]||null):null;
  html+='<article class="sheet"><div class="sheet-heading"><strong>Arkusz '+physical+'</strong><span>'+
      (opts.duplex?'Duplex · '+(opts.binding==="long"?"długi bok":"krótki bok"):'Simplex')+
      '</span></div><div class="faces">'+face(front,"AWERS")+face(back,"REWERS")+'</div></article>';
  i+=opts.duplex?2:1;
 }
 if(planned.sheets>limit)html+='<p class="muted">Widocznych pierwszych '+limit+' arkuszy z '+number(planned.sheets)+'. Pełny plan znajduje się w wynikowym PDF.</p>';
 $("sheetPreview").innerHTML=html;
 $("sheetPreview").hidden=false;
 $("emptyPlan").hidden=true;
}
function renderPreview(){
 if(!state.docs.length){
  $("emptyPlan").hidden=false;$("sheetPreview").hidden=true;
  for(const id of ("statDocs","statPages","statBlanks","statSheets"))$(id).textContent="0";
  $("prepare").disabled=true;return;
 }
 try{
  const p=buildLocal();
  $("statDocs").textContent=number(state.docs.length);
  $("statPages").textContent=number(p.pages.length);
  $("statBlanks").textContent=number(p.blanks);
  $("statSheets").textContent=number(p.sheets);
  drawPages(p);
  $("prepare").disabled=state.busy;
 }catch(e){
  $("sheetPreview").hidden=true;$("emptyPlan").hidden=false;
  $("emptyPlan").querySelector("p").textContent=e.message;
  $("prepare").disabled=true;
 }
}
async function preparePacket(){
 if(!state.docs.length)throw new Error("Dodaj dokumenty.");
 const p=buildLocal();
 if(!p.pages.length)throw new Error("Pusty pakiet.");
 const documents=state.docs.map(x=>({
   source:x.source,title:x.name,boundaries_after:parseBoundaries(x.boundaryText,x.pages)
 }));
 const title=$("jobTitle").value.trim()||"Komplet dokumentów";
 const result=await api("/v1/auto/packets",jsonOpts({documents,title,options:p.options}));
 state.packet=result;
 const full=await api("/v1/auto/packets/"+result.id);
 if(full?.manifest?.pages){
  drawPages({pages:full.manifest.pages.map(x=>({source:x.source,name:x.document,sourcePage:x.source_page,blank:x.blank})),
    options:result.options,sheets:result.sheets});
 }
 $("download").href="/v1/auto/packets/"+result.id+"/pdf";
 $("download").hidden=false;
 $("print").hidden=false;
 $("print").disabled=!(state.device?.ready&&state.device?.physical_print_enabled);
 $("jobNotice").hidden=false;
 $("jobNotice").textContent="Pakiet "+result.id.slice(0,12)+": "+number(result.pages)+" stron, "+result.sheets+
   " arkuszy, "+result.inserted_blanks+" pustych rewersów. Przygotowanie PDF nie powoduje drukowania.";
 await history();
 notify("Pakiet PDF przygotowany. Sprawdź układ i dopiero potem wybierz druk.");
}
async function dispatch(){
 const p=state.packet;
 if(!p||p.status!=="prepared")throw new Error("Najpierw przygotuj pakiet.");
 if(!state.device?.ready||!state.device.physical_print_enabled)
  throw new Error("Drukarka lub funkcja druku nie jest dostępna.");
 const text="Wydrukować zatwierdzony pakiet „"+p.title+"” ("+p.pages+" stron, "+p.sheets+" arkuszy) na HP 192.0.2.10? Operacji nie można automatycznie ponowić.";
 if(!window.confirm(text))return;
 const id=crypto.randomUUID();
 const answer=await api("/v1/auto/packets/"+p.id+"/print",
   jsonOpts({packet_id:p.id,request_id:id,approved:true}));
 state.packet=answer;
 $("print").disabled=true;
 $("jobNotice").hidden=false;
 $("jobNotice").textContent="Przesyłanie zadania "+p.id.slice(0,12)+". Stan: "+answer.status+". Nie ponawiaj automatycznie wydruku.";
 await history();
 notify("Zadanie przyjęte. Trwa przekazywanie jednego kompletnego strumienia do drukarki.");
}
async function history(){
 const r=await api("/v1/auto/packets");
 $("historyList").innerHTML=(r.packets?.length?r.packets.map(p=>
 '<div class="history-row"><strong title="'+esc(p.title)+'">'+esc(p.title)+'</strong>'+
 '<button type="button" data-show="'+p.id+'">Podgląd</button>'+
 '<small>'+number(p.pages)+' stron · '+number(p.sheets)+' arkuszy · '+esc(p.status)+
 ' · '+esc((p.created_at||"").replace("T"," ").slice(0,16))+'</small></div>'
 ).join(""):'<p class="muted">Nie ma przygotowanych pakietów.</p>');
}
async function showPacket(id){
 if(!/^[a-f0-9]{32}$/.test(id))throw new Error("Nieprawidłowy identyfikator.");
 const p=await api("/v1/auto/packets/"+id);state.packet=p;
 $("statDocs").textContent=number(p.manifest?.files?.length||0);
 $("statPages").textContent=number(p.pages);
 $("statBlanks").textContent=number(p.inserted_blanks);
 $("statSheets").textContent=number(p.sheets);
 drawPages({pages:(p.manifest?.pages||[]).map(x=>({
   source:x.source,name:x.document,sourcePage:x.source_page,blank:x.blank
 })),options:p.options,sheets:p.sheets});
 $("download").href="/v1/auto/packets/"+p.id+"/pdf";$("download").hidden=false;
 $("print").hidden=false;$("print").disabled=!(p.status==="prepared"&&state.device?.ready&&state.device?.physical_print_enabled);
 $("jobNotice").hidden=false;
 $("jobNotice").textContent="Status: "+p.status+" · Zadanie "+p.id.slice(0,12)+
   (p.error?" · "+p.error:"")+
   (p.printer_before!=null?" · Licznik początkowy "+p.printer_before:"")+
   (p.printer_after!=null?" · Licznik końcowy "+p.printer_after:"");
 location.hash="preview";
}
async function updateStatus(){
 if(!state.packet||!["sending","submitted","monitoring"].includes(state.packet.status))return;
 try{
  const now=await api("/v1/auto/packets/"+state.packet.id);
  if(now.status!==state.packet.status){state.packet=now;await showPacket(now.id);await history();}
 }catch(e){}
}
async function saveDefaults(){
 const values=optionValues();
 await api("/v1/auto/settings",jsonOpts(values,"PUT"));
 notify("Zapisano domyślne parametry wydruku na serwerze.");
}
function bind(){
 const drop=$("dropzone");
 drop.addEventListener("dragover",e=>{e.preventDefault();drop.classList.add("drag")});
 drop.addEventListener("dragleave",e=>{e.preventDefault();drop.classList.remove("drag")});
 drop.addEventListener("drop",e=>{e.preventDefault();drop.classList.remove("drag");run(()=>upload(e.dataTransfer.files))});
 $("fileInput").addEventListener("change",e=>{const files=e.target.files;run(()=>upload(files));e.target.value=""});
 $("addRepo").addEventListener("click",()=>run(addRepo));
 $("repoPath").addEventListener("keydown",e=>{if(e.key==="Enter")run(addRepo)});
 $("fileList").addEventListener("input",e=>{
  const i=Number(e.target.dataset.boundaryIndex);
  if(!Number.isInteger(i)||!state.docs[i])return;
  state.docs[i].boundaryText=e.target.value;setModified();
 });
 $("fileList").addEventListener("click",e=>{
  const btn=e.target.closest("button");if(!btn)return;
  if(btn.dataset.remove!==undefined){state.docs.splice(Number(btn.dataset.remove),1);}
  else if(btn.dataset.moveUp!==undefined){
   const i=Number(btn.dataset.moveUp);if(i>0)[state.docs[i-1],state.docs[i]]=[state.docs[i],state.docs[i-1]];
  }else if(btn.dataset.moveDown!==undefined){
   const i=Number(btn.dataset.moveDown);if(i<state.docs.length-1)[state.docs[i],state.docs[i+1]]=[state.docs[i+1],state.docs[i]];
  }else{return}
  renderFiles();setModified();
 });
 for(const id of ["duplexMode","binding","tray","dpi","copies","jobTitle"]){
  $(id).addEventListener("change",setModified);
 }
 $("refreshPrinter").addEventListener("click",()=>run(printer));
 $("prepare").addEventListener("click",()=>run(preparePacket));
 $("saveDefaults").addEventListener("click",()=>run(saveDefaults));
 $("print").addEventListener("click",()=>run(dispatch));
 $("refreshHistory").addEventListener("click",()=>run(history));
 $("historyList").addEventListener("click",e=>{
  const target=e.target.closest("[data-show]");
  if(target)run(()=>showPacket(target.dataset.show));
 });
 $("themeButton").addEventListener("click",()=>{
  const dark=document.documentElement.dataset.theme==="dark";
  document.documentElement.dataset.theme=dark?"light":"dark";
  localStorage.setItem("hp-studio-theme",dark?"light":"dark");
 });
}
async function init(){
 document.documentElement.dataset.theme=localStorage.getItem("hp-studio-theme")==="dark"?"dark":"light";
 bind();renderPreview();
 try {
  const config=await api("/v1/auto/settings");
  state.settings=config;
  applyOptions(config.defaults);
  await Promise.all([printer(),history()]);
 }catch(e){notify("Nie można wczytać ustawień: "+e.message,true);}
 setInterval(()=>{printer();updateStatus();},10000);
}
init();
