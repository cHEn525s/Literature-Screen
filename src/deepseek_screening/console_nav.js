/* Navigation follows the current project; no shared persistent active-project state. */
(()=>{
 const nav=document.createElement('nav');nav.className='console-nav';nav.setAttribute('aria-label','文献筛选流程');
 const routes=[['/projects','项目与文献资料入库'],['/supplements','补充材料核查'],['/','资料完整性与对应核对'],['/api-review','API 纳排复核'],['/final-review','最终结论与待核确认']];
 for(const [path,label] of routes){const a=document.createElement('a');a.dataset.path=path;a.textContent=label;if(location.pathname===path)a.setAttribute('aria-current','page');nav.append(a)}
 const projectName=document.getElementById('activeProjectName');if(projectName){projectName.hidden=false;nav.append(projectName)}
 document.querySelector('body>header').after(nav);
 function update(){
  const query=new URLSearchParams(location.search);
  const pid=document.getElementById('projects')?.value||query.get('project')||'legacy';
  const batch=['/','/api-review'].includes(location.pathname)?query.get('numbers'):null;
  for(const a of nav.querySelectorAll('a')){
   const params=new URLSearchParams({project:pid});
   if(batch&&['/','/api-review'].includes(a.dataset.path))params.set('numbers',batch);
   a.href=a.dataset.path+'?'+params;
  }
 }
 update();nav.addEventListener('pointerdown',update);nav.addEventListener('focusin',update);
 document.addEventListener('workbench-batch-change',update);
 const selector=document.getElementById('projects');if(selector){selector.addEventListener('change',update);new MutationObserver(update).observe(selector,{childList:true,subtree:true})}
})();
