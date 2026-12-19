/* search box behaviour; needs ManualSearch and the index at assets/search-index.json */
(function(){const q=document.getElementById('q'),res=document.getElementById('res');if(!q)return;const R=document.documentElement.dataset.root||'';let idx=null,sel=-1;
const esc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function load(){if(!idx)idx=await (await fetch(R+'assets/search-index.json')).json();return idx}
async function run(){const v=q.value;if(!v.trim()){res.hidden=true;return}const ix=await load(),r=ManualSearch.search(ix,v);
 let h='<div class="sec">Tools</div>'+(r.tools.slice(0,14).map(t=>`<a href="${R}page/${t.s}.html"><span><b>${esc(t.l)}</b> <small>${esc(t.tab)} › ${esc(t.g)}</small><br><small>${esc((t.t||'').slice(0,110))}</small></span></a>`).join('')||'<div class="sec" style="text-transform:none">no tool found</div>');
 if(r.options.length)h+='<div class="sec">Options</div>'+r.options.slice(0,8).map(o=>`<a href="${R}page/${o.tools[0]}.html#opt-${encodeURIComponent(o.name)}"><span><b>${esc(ManualSearch.human(o.name))}</b> <small>in ${o.tools.length} tools</small></span></a>`).join('');
 h+=`<div class="sec"><a href="${R}options.html?q=${encodeURIComponent(v)}" style="padding:0">Options index for “${esc(v)}” →</a></div>`;res.innerHTML=h;res.hidden=false;sel=-1}
q.addEventListener('input',run);q.addEventListener('keydown',e=>{const it=[...res.querySelectorAll('a')];if(e.key==='ArrowDown')sel=Math.min(it.length-1,sel+1);else if(e.key==='ArrowUp')sel=Math.max(0,sel-1);else if(e.key==='Enter'&&it.length){it[Math.max(sel,0)].click();return}else if(e.key==='Escape'){res.hidden=true;q.blur();return}else return;it.forEach((a,i)=>a.classList.toggle('sel',i===sel));e.preventDefault()});
document.addEventListener('keydown',e=>{if(e.key==='/'&&!['INPUT','SELECT','TEXTAREA'].includes(document.activeElement.tagName)){e.preventDefault();q.focus()}});
document.addEventListener('click',e=>{if(!e.target.closest('.search'))res.hidden=true});
const of=document.getElementById('of');if(of){const p=new URLSearchParams(location.search).get('q');if(p)of.value=p;const f=()=>{const v=of.value.toLowerCase();document.querySelectorAll('#ol tr[data-o]').forEach(r=>r.hidden=v&&!r.dataset.o.includes(v))};of.oninput=f;f()}})();
