// Loaded after app.js. All model and audio requests stay on the local server.
const Director = (() => {
  const $ = id => document.getElementById("dr-" + id);
  const tr = (zh, en) => CURRENT_LANG === "en" ? en : zh;
  const make = (tag, text, klass = "") => {
    const node = document.createElement(tag);
    node.className = klass;
    node.textContent = text;
    return node;
  };
  let rows = [], view = [], current, tracks = [], chosen = 0, page = 0;
  let autorun = false, busy = false, latest = null, wave = [], serial = 0, context, origin;
  const size = 48;
  const slots = () => ({base:tr("固定音色","Identity"), calm:tr("平静","Calm"), joy:tr("喜悦","Joy"),
    anger:tr("愤怒","Angry"), fear:tr("恐惧","Afraid"), sad:tr("悲伤","Sad")});
  const knobs = ["age_note","texture","pitch_min","pitch_max","reverb_mix","adaptive_room","early_echo","reuse_duplicates"];
  const modes = () => ({all:tr("全部","All"),latest:tr("本轮","Latest"),risk:tr("待查异常","Flagged"),
    pending:tr("待复核","Pending"), approved:tr("已通过","Approved"), rework:tr("返工","Rework"),
    splice:tr("原声拼接","Spliced"), takes:tr("有候选","Versions")});
  const why = {late_onset:"起音偏迟",long_tail:"长尾",long_pause:"长停顿",possible_omission:"疑似漏字",
    asr_loop:"转写疑似循环，需试听",possible_insertion:"疑似多字",asr_mismatch:"转写差异",repeated_ending:"疑似重复尾音",
    missing_lip_sync:"缺少口型",corrupt_fuz_header:"文件头损坏",decode_failed:"解码失败",
    clipped_output:"削波",near_silent_output:"近静音",speaker_drift:"声纹偏移",pitch_drift:"音高偏移"};
  const label = flag => tr(why[flag] || flag.replace("name_check:", "专名 · ").replace("duration_ratio_", "时长比 "), flag);
  const safeUrl = path => "/api/preview?path=" + encodeURIComponent(path);
  const scene = r => r.stem.split("_").filter(Boolean).slice(0,2).join(" · ");
  const match = (r, m) => m==="all" || r.review===m || m==="latest" && latest?.has(r.key)
    || m==="risk" && r.review!=="approved" && r.suspicion_score>0
    || m==="splice" && (r.splice_prefix_sec || r.splice_tail_from_sec)
    || m==="takes" && r.takes?.length;
  const button = (text, handler, active=false) => {
    const a = make("button", text, active?"btn-primary":"btn-secondary");
    a.type = "button"; a.onclick = handler;
    return a;
  };
  function setup() {
    const t = tr;
    $("root").innerHTML = `
      <div class="dr-bar">
        <button id="dr-basic" class="btn-secondary">${t("停顿与音质","Timing & quality")}</button>
        <button id="dr-asr" class="btn-secondary">${t("全量中文转写","Transcribe all")}</button>
        <button id="dr-voices" class="btn-secondary">${t("声纹与音高","Voice consistency")}</button>
        <button id="dr-batch" class="btn-secondary">${t("批量生成返工候选","Render rework queue")}</button>
        <label><input type="checkbox" id="dr-blind"> ${t("隐藏字幕","Hide script")}</label>
        <button id="dr-classic" class="btn-ghost">${t("切换树状列表","Toggle tree")}</button>
      </div>
      <div id="dr-info" role="status"></div>
      <div class="dr-grid" id="dr-body">
        <aside>
          <div class="dr-bar"><select id="dr-filter" aria-label="Filter"></select><select id="dr-sort" aria-label="Sort">
            <option value="score">${t("按风险","By risk")}</option><option value="voice_type">${t("按角色","By voice")}</option>
            <option value="stem">${t("按场景","By scene")}</option></select></div>
          <input id="dr-query" class="text-input" type="search" placeholder="${t("搜索台词、角色、插件或场景","Search script, voice or plugin")}">
          <div id="dr-queue"></div>
          <div class="dr-bar"><button id="dr-left" class="btn-secondary">‹</button><span id="dr-page"></span><button id="dr-right" class="btn-secondary">›</button></div>
        </aside>
        <article id="dr-detail">
          <div class="dr-bar"><strong id="dr-speaker"></strong><span id="dr-badge"></span>
            <button id="dr-prev" class="btn-ghost">↑</button><button id="dr-next" class="btn-ghost">↓</button>
          </div>
          <div id="dr-key"></div><div id="dr-flags" class="dr-bar"></div>
          <div id="dr-script"></div>
          <div id="dr-tracks" class="dr-bar"></div>
          <div id="dr-wavebox"><canvas id="dr-wave" width="1200" height="124" aria-label="Waveform"></canvas>
            <audio controls preload="metadata" id="dr-audio"></audio></div>
          <div class="dr-bar"><small>${t("点击波形定位 · 空格播放 · A 原声 · B 中配 · C 候选","Seek on waveform · Space play · A original · B dubbed · C take")}</small>
            <button class="btn-secondary" id="dr-apply"></button></div>
          <div id="dr-editor">
            <details id="dr-roles">
              <summary>${t("角色参考、音高与混响","References, pitch & room")}</summary>
              <div class="dr-bar">
                <select id="dr-slot" aria-label="Reference slot"></select>
                <button class="btn-secondary" id="dr-bind">${t("绑定当前中配","Bind installed take")}</button>
                <button class="btn-ghost" id="dr-unbind">${t("解除绑定","Unbind")}</button>
              </div>
              <small id="dr-ref"></small>
              <div class="dr-bar">
                <input class="text-input" id="dr-age_note" maxlength="80" placeholder="${t("年龄感提示","Age direction")}">
                <input class="text-input" id="dr-texture" maxlength="80" placeholder="${t("音色质感提示","Texture direction")}">
              </div>
              <div class="dr-bar">
                <label>${t("最低音高","Min Hz")} <input id="dr-pitch_min" type="number" min="0" max="500"></label>
                <label>${t("最高音高","Max Hz")} <input id="dr-pitch_max" type="number" min="0" max="500"></label>
                <label>${t("混响","Room")} <input id="dr-reverb_mix" type="number" min="0" max="2" step="0.05"></label>
              </div>
              <small>${t("音高以 Hz 为单位，设为 0 则不检查该边界。","Set either pitch bound to 0 to skip that check.")}</small>
              <div class="dr-bar">
                <label><input type="checkbox" id="dr-adaptive_room"> ${t("自适应混响","Adaptive room")}</label>
                <label><input type="checkbox" id="dr-early_echo"> ${t("早期反射","Early reflections")}</label>
                <label><input type="checkbox" id="dr-reuse_duplicates"> ${t("同角色同参数复用重复台词","Reuse identical lines")}</label>
                <button class="btn-secondary" id="dr-cast">${t("保存角色设置","Save voice")}</button>
              </div>
            </details>
            <details>
              <summary>${t("全局读音替换","Pronunciation dictionary")}</summary>
              <div class="dr-bar">
                <input id="dr-name" class="text-input" list="dr-names" placeholder="${t("字幕原词","Written form")}">
                <datalist id="dr-names"></datalist>
                <input id="dr-reading" class="text-input" placeholder="${t("朗读替换，留空删除","Reading, blank to delete")}">
                <button id="dr-pronounce" class="btn-secondary">${t("保存读音","Save reading")}</button>
              </div>
            </details>
            <label>${t("朗读稿","Spoken script")}<textarea id="dr-text" class="text-area" rows="2"></textarea></label>
            <label><input id="dr-trim" type="checkbox"> ${t("缩短候选尾静音至 0.35 秒（仅当静音 ≥ 0.8 秒且未拼接句尾）","Trim candidate tail to 0.35 s if silent ≥ 0.8 s without a suffix")}</label>
            <div class="dr-bar"><select id="dr-emotion" aria-label="Acting reference"></select>
              <select id="dr-mode" aria-label="Style">
              <option value="inherit">${t("继承角色语气","Inherit")}</option><option value="neutral">${t("无提示","Neutral")}</option><option value="custom">${t("自定义语气","Custom")}</option></select>
              <input class="text-input" id="dr-style" placeholder="${t("单句表演提示","Delivery notes")}"></div>
            <div class="dr-bar">
              <label>${t("句首保留至","Prefix to")} <input id="dr-prefix" type="number" min="0" step="0.001"> s</label>
              <button id="dr-start" class="btn-ghost">${t("取原声位置","Set here")}</button>
              <label>${t("句尾保留自","Tail from")} <input id="dr-tail" type="number" min="0" step="0.001"> s</label>
              <button id="dr-end" class="btn-ghost">${t("取原声位置","Set here")}</button>
            </div>
          </div>
          <div class="dr-bar" id="dr-actions">
            <button id="dr-approve" class="btn-primary">${t("通过当前中配","Approve installed")}</button>
            <button id="dr-rework" class="btn-secondary">${t("保存返工稿","Save rework")}</button>
            <button id="dr-reset" class="btn-ghost">${t("待复核","Pending")}</button>
            <select id="dr-count" aria-label="Takes"><option>1</option><option selected>2</option><option>3</option></select>
            <button id="dr-take" class="btn-secondary">${t("生成候选","Render takes")}</button>
          </div>
        </article>
      </div>`;
    $("basic").onclick = () => send("analyse");
    $("asr").onclick = () => send("asr");
    $("voices").onclick = () => send("voices");
    $("slot").onchange = showReference;
    for (const action of ["bind","unbind"]) {
      $(action).onclick=()=>send(action,[{...request(current),slot:$("slot").value}]);
    }
    $("cast").onclick=()=>{
      const settings=Object.fromEntries(knobs.map(k=>[k,$(k).type==="checkbox"?$(k).checked:$(k).value]));
      send("cast",[{...request(current),settings}]);
    };
    $("name").oninput=()=>$("reading").value=state.profiles?.pronunciation_overrides?.[$("name").value]||"";
    $("pronounce").onclick=()=>send("pronounce",[{...request(current),name:$("name").value,reading:$("reading").value}]);
    $("batch").onclick = () => send("candidate",rows.filter(r=>r.review==="rework").map(r=>request(r,"rework",r.draft)));
    $("classic").onclick = () => {
      const tree=document.getElementById("dr-tree");
      tree.hidden=!tree.hidden; $("body").hidden=!tree.hidden;
      if(!tree.hidden){ $("audio").pause(); renderPreviewList(); }
    };
    $("prev").onclick=()=>jump(-1); $("next").onclick=()=>jump(1);
    $("left").onclick=()=>select(view[(page-1)*size]); $("right").onclick=()=>select(view[(page+1)*size]);
    $("query").oninput=()=>filter(); $("filter").onchange=()=>filter(); $("sort").onchange=()=>filter();
    $("blind").onchange=()=>{hideScript();list()};
    $("audio").ontimeupdate=draw;
    $("audio").onerror=()=>{$("info").textContent=tr("音频无法播放，请检查源文件。","Cannot play source.")};
    $("wave").onclick=e=>seek(e.offsetX/e.target.clientWidth*($("audio").duration||0));
    $("style").oninput=()=>$("mode").value=$("style").value.trim()?"custom":"inherit";
    for (const [id,field] of [["start","prefix"],["end","tail"]]) {
      $(id).onclick=()=>{
        if (chosen!==0) return track(0);
        $(field).value=$("audio").currentTime.toFixed(3);draw();
      };
      $(field).oninput=draw;
    }
    $("apply").onclick=()=>send("switch",[{...request(current),take:tracks[chosen].id}]);
    $("approve").onclick=()=>send("review",[request(current,"approved")]);
    $("reset").onclick=()=>send("review",[request(current,"pending")]);
    $("rework").onclick=()=>draft(false); $("take").onclick=()=>draft(true);
    document.getElementById("dr-tree").hidden=true;
  }

  function request(r, review="pending", draft=null) {
    return {key:r.key, revision:r.revision,review,draft};
  }
  function draft(render) {
    const style=$("mode").value==="neutral"?"":$("mode").value==="inherit"?null:$("style").value.trim();
    const d={style,emotion:$("emotion").value,trim_tail:$("trim").checked,text:$("text").value.trim(),prefix:Number($("prefix").value),tail:Number($("tail").value)};
    if (!d.text || ($("mode").value==="custom" && !style) || d.prefix<0 || d.tail<0 || d.tail && d.tail<=d.prefix) {
      $("info").textContent=tr("请检查朗读稿、语气和拼接时间。","Check script, style and cuts.");return;
    }
    send(render?"candidate":"review",[request(current,"rework",d)]);
  }

  async function send(action,entries=[]) {
    if (busy || action==="candidate" && !entries.length) return;
    busy=true;
    const info=$("info"),root=origin;
    $("body").inert=true;
    info.textContent=tr("处理中，当前中配仍可保留。","Processing…");
    const poll=setInterval(async()=>{
      try {
        const progress=await fetch("/api/director/progress").then(r=>r.json());
        if(progress.total) info.textContent=tr("处理中 ","Working ")+progress.done+" / "+progress.total;
      }catch{}
    },1200);
    try{
      const result=await fetch("/api/director",{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({action,entries,mo2_path:root,csv_path:state.config.csv_path,count:+$("count").value})}).then(r=>r.json());
      if (!result.ok) throw Error(result.message);
      if (["cast","bind","unbind","pronounce"].includes(action)) await loadVoiceProfiles();
      info.textContent=result.errors?.length?result.errors.map(e=>e.key+" · "+e.message).join(" / "):
        tr("处理完成，共 ","Finished · ")+(result.analysed??result.completed.length);
      if (action==="review") {
        // Only the verdict changed, so there is no need to read every voice file again.
        const done=new Set(result.completed);
        for (const e of entries) if (done.has(e.key)) {
          const row=rows.find(r=>r.key===e.key);
          if (row) Object.assign(row,{review:e.review,draft:e.draft});
        }
        if (origin===root) load(rows);
      } else if (state.config.mo2_path===root && document.getElementById("step-preview").classList.contains("active"))
        socket.emit("load_output_voices",{mo2_path:root,csv_path:state.config.csv_path});
    }catch(e){info.textContent=String(e.message)}
    finally{clearInterval(poll);busy=false;$("body").inert=false}
  }

  function hideScript() {
    const blind=$("blind").checked;
    $("script").hidden=blind; $("editor").hidden=blind;
    $("root").classList.toggle("dr-blind",blind);
  }
  function list(){
    const parts=view.slice(page*size,(page+1)*size).map(r=>{
      const a=make("button","","dr-row"+(r===current?" selected":""));
      a.onclick=()=>select(r);
      a.append(make("small",modes()[r.review]+" · "+(r.flags.map(label).join(" / ")||scene(r))),
        make("b",r.voice_type),make("span",$("blind").checked?r.stem:r.chinese_text));
      return a;
    });
    $("queue").replaceChildren(...parts);
    $("page").textContent=(view.length?page+1:0)+" / "+Math.ceil(view.length/size);
    $("left").disabled=page===0; $("right").disabled=(page+1)*size>=view.length;
    $("prev").disabled=view.indexOf(current)<=0; $("next").disabled=view.indexOf(current)+1>=view.length;
    const selected=$("queue").querySelector(".selected");
    if(selected) $("queue").scrollTop=Math.max(0,selected.offsetTop-$("queue").clientHeight*.3);
  }
  function filter(keep){
    const q=$("query").value.trim().toLowerCase(),m=$("filter").value,sort=$("sort").value;
    view=rows.filter(r=>match(r,m)&&[r.key,r.chinese_text,r.english_text,r.asr_text,r.flags.map(label)].join(" ").toLowerCase().includes(q));
    if(sort!=="score") view.sort((a,b)=>a[sort].localeCompare(b[sort])||a.key.localeCompare(b.key));
    select(view.find(r=>r.key===keep)||view[0]);
  }
  function jump(n){const next=view[view.indexOf(current)+n];if(next)select(next)}
  function showReference(){
    const ref=current.cast?.acting_refs?.[$("slot").value];
    $("ref").textContent=ref?[ref.key,ref.text,ref.pitch && ref.pitch+" Hz"].filter(Boolean).join(" · "):tr("未绑定","Unbound");
    $("unbind").disabled=!ref;
  }
  function select(r){
    current=r; page=r?Math.floor(view.indexOf(r)/size):0;
    $("audio").pause();$("detail").hidden=!r;list();if(!r)return;
    $("key").textContent=r.plugin+" / "+r.stem;
    $("speaker").textContent=r.voice_type;
    $("badge").textContent=modes()[r.review]+" · "+Number(r.gen_duration||0).toFixed(2)+" s";
    const marks=r.timing?.marks||[];
    $("flags").replaceChildren(...r.flags.filter(f=>!marks.some(m=>m.reason===f)).map(f=>make("span",label(f))),
      ...marks.map(m=>button(label(m.reason)+" "+m.at.toFixed(2)+" s",()=>track(1,true,Math.max(0,m.at-.35)))));
    const lines=[[tr("游戏字幕","Subtitle"),r.subtitle],[tr("英文","English"),r.english_text],
      [tr("实际朗读","Spoken"),r.spoken_text],[tr("机器回听","ASR"),r.asr_text||r.asr_error]]
      .filter(x=>x[1]).map(([s,t])=>make("p",s+"　"+t));
    const stats = [r.pitch_hz && r.pitch_hz+" Hz", r.speaker_similarity!=null &&
      tr("同角色余弦相似度 ","Within-voice cosine ")+r.speaker_similarity,
      r.speaker_similarity!=null && r.gen_duration>0 && r.gen_duration<1.1 && tr("短句声纹置信度低，建议与长句对听","Short sample · compare with a longer line"),
      r.speaker_skip && tr("跳过声纹检查 · ","Voice check skipped · ")+r.speaker_skip].filter(Boolean);
    if(stats.length)lines.push(make("p",stats.join("　")));
    $("script").replaceChildren(...lines);
    const refs=r.cast?.acting_refs||{}, slot=$("slot").value;
    $("slot").replaceChildren(...Object.entries(slots()).map(([k,title])=>new Option(title+(refs[k]?" ✓":""),k)));
    $("slot").value=slot||"base"; showReference();
    $("emotion").replaceChildren(new Option(tr("默认表演","Default acting"),""),
      ...Object.entries(slots()).filter(([k])=>k!=="base"&&refs[k]).map(([k,title])=>new Option(title,k)));
    $("emotion").value=r.draft?.emotion??r.emotion??"";
    $("trim").checked=!!(r.draft?.trim_tail??r.trim_tail);
    for(const k of knobs){
      const el=$(k),v=r.cast?.[k];
      if(el.type==="checkbox")el.checked=!!v;else el.value=v??"";
    }
    $("names").replaceChildren(...Object.keys(state.profiles?.pronunciation_overrides||{}).map(k=>new Option(k,k)));
    const d=r.draft||{text:r.chinese_text,style:r.style_override,prefix:r.splice_prefix_sec,tail:r.splice_tail_from_sec};
    for(const k of ["text","style","prefix","tail"]) $(k).value=d[k]??"";
    $("mode").value=d.style==null?"inherit":d.style===""?"neutral":"custom";
    tracks=[{title:tr("A 原声","A Source"),path:r.original_path},{title:tr("B 当前","B Installed"),path:r.fuz_path},
      ...r.takes.map((t,i)=>({...t,title:(t.kind==="history"?tr("历史","History"):tr("候选","Take"))+" "+(i+1)}))];
    $("tracks").replaceChildren(...tracks.map((t,i)=>{
      const a=button(t.title,()=>track(i)); a.disabled=!t.path;a.title=t.date||"";return a
    }));
    hideScript();track(1,false);
  }
  function draw(){
    const canvas=$("wave"),ctx=canvas.getContext("2d"),w=canvas.width,h=canvas.height;
    const audio=$("audio"),duration=audio.duration||1,x=w*audio.currentTime/duration;
    ctx.clearRect(0,0,w,h);
    if(chosen===0){
      ctx.fillStyle="#10b98133";ctx.fillRect(0,0,w*Number($("prefix").value)/duration,h);
      const start=+$("tail").value;if(start>0)ctx.fillRect(w*start/duration,0,w,h);
    }
    wave.forEach((v,k)=>{ctx.fillStyle=k*4<x?"#4f46e5":"#8095b3";ctx.fillRect(k*4,h/2-v,3,2*v)});
    ctx.fillStyle="#f59e0b";ctx.fillRect(x,0,3,h);
  }
  function seek(pos){const audio=$("audio");audio.currentTime=pos;audio.play().catch(()=>{})}
  async function track(i,run=true,at=0){
    if(!tracks[i]?.path)return;
    chosen=i;const seq=++serial,audio=$("audio"),t=tracks[i];
    const url=safeUrl(t.path)+"&version="+encodeURIComponent(t.id||current.revision);wave=[];audio.pause();audio.src=url;audio.load();
    audio.onloadedmetadata=()=>{draw();if(run)seek(at)};
    Array.from($("tracks").children).forEach((a,j)=>a.className=j===i?"btn-primary":"btn-secondary");
    $("apply").hidden=i<2;$("apply").textContent=t.kind==="history"?tr("回滚到此版","Restore"):tr("采用此候选","Adopt");
    $("start").disabled=$("end").disabled=i!==0;
    draw();
    try{
      context ||= new AudioContext();
      const buf=await fetch(url).then(r=>r.arrayBuffer()).then(data=>context.decodeAudioData(data));
      if(seq!==serial)return;
      const pcm=buf.getChannelData(0),step=Math.ceil(pcm.length/300);
      const bars=Array.from({length:300},(_,k)=>{let v=0;for(let j=k*step;j<Math.min(pcm.length,(k+1)*step);j++)v=Math.max(v,Math.abs(pcm[j]));return v});
      const peak=Math.max(.001,...bars);wave=bars.map(v=>Math.max(1,55*Math.sqrt(v/peak)));draw();
    }catch{if(seq===serial)$("info").textContent=tr("波形加载失败","Waveform unavailable")}
  }

  document.addEventListener("keydown",e=>{
    if(!current||busy||!$("body")?.offsetWidth||e.ctrlKey||e.altKey||e.metaKey||
      ["INPUT","SELECT","AUDIO","TEXTAREA"].includes(e.target.tagName)||document.querySelector(".modal:not(.hidden)"))return;
    const f={a:()=>track(0),b:()=>track(1),c:()=>track(2),arrowdown:()=>jump(1),arrowup:()=>jump(-1),
      " ":()=>$("audio").paused?$("audio").play():$("audio").pause()}[e.key.toLowerCase()];
    if(f){e.preventDefault();f()}
  });
  function load(items){
    if(!$("body")||origin!==state.config.mo2_path){origin=state.config.mo2_path;setup();current=null}
    rows=items;
    if(!state.profiles?.pronunciation_overrides)loadVoiceProfiles().then(()=>{
      $("names").replaceChildren(...Object.keys(state.profiles?.pronunciation_overrides||{}).map(k=>new Option(k,k)));
    });
    const mode=autorun?"latest":$("filter").value;
    $("filter").replaceChildren(...Object.entries(modes()).filter(([m])=>m!=="latest"||latest)
      .map(([m,title])=>new Option(title+" · "+rows.filter(r=>match(r,m)).length,m)));
    $("filter").value=mode||"all";$("batch").disabled=!rows.some(r=>r.review==="rework");
    filter(current?.key);
    if(autorun && latest){
      const entries=rows.filter(r=>latest.has(r.key)).map(r=>request(r));
      autorun=false;
      if(entries.length)send("asr",entries);
    }
  }
  return {load, nextBatch(keys){autorun=true;latest=new Set(keys)},pause(){ $("audio")?.pause() }};
})();
