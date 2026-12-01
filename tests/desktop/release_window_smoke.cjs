/* Drive the unpacked Windows application. Playwright is only an external test driver. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');
const {spawn, execFile} = require('node:child_process');
const run = require('node:util').promisify(execFile);
const {chromium} = require('playwright');

const [exe, temporary, workspace, evidence] = process.argv.slice(2).map(p => path.resolve(p));
const source = path.join(temporary, '原始资料');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const powershell = path.join(process.env.SystemRoot, 'System32/WindowsPowerShell/v1.0/powershell.exe');

async function portNumber() {
  const probe = net.createServer();
  await new Promise(resolve => probe.listen(0, '127.0.0.1', resolve));
  const port = probe.address().port;
  await new Promise(resolve => probe.close(resolve));
  return port;
}

async function exercise() {
  const profile = fs.mkdtempSync(path.join(temporary, 'profile-'));
  const local = path.join(profile, 'AppData/Local');
  const runtimeTemp = path.join(temporary, 'runtime-temp');
  for (const folder of [local, runtimeTemp, evidence,path.join(profile,'Downloads')]) fs.mkdirSync(folder, {recursive:true});
  assert(!fs.existsSync(path.join(local,'Literature-Screen/pointer.json')));
  assert(!fs.existsSync(workspace), 'acceptance requires a fresh workspace');
  const env = {};
  for (const key of ['SystemRoot','windir','SystemDrive','ComSpec','ProgramFiles','ProgramFiles(x86)',
                     'CommonProgramFiles','CommonProgramFiles(x86)','ProgramW6432','PROGRAMDATA','OS',
                     'PROCESSOR_ARCHITECTURE','NUMBER_OF_PROCESSORS','USERNAME','USERDOMAIN','PATHEXT']) {
    if (process.env[key]) env[key] = process.env[key];
  }
  const port = await portNumber();
  Object.assign(env, {LOCALAPPDATA:local, APPDATA:path.join(profile,'AppData/Roaming'), USERPROFILE:profile,
    HOMEDRIVE:path.parse(profile).root.slice(0,2), HOMEPATH:profile.slice(2),
    TEMP:runtimeTemp, TMP:runtimeTemp, PATH:path.join(env.SystemRoot,'System32')+';'+env.SystemRoot,
    WEBVIEW2_USER_DATA_FOLDER:path.join(profile,'WebView2'),
    WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS:'--remote-debugging-address=127.0.0.1 --remote-debugging-port='+port});
  const app = spawn(exe, [], {cwd:temporary, env, stdio:'ignore'});
  const trace = {executable:path.basename(exe), pid:app.pid, activated_venv:false,
    pythonpath_present:Object.hasOwn(env,'PYTHONPATH'), virtual_env_present:Object.hasOwn(env,'VIRTUAL_ENV'),
    search_path:env.PATH.split(';').map(p=>path.basename(p)), fresh_pointer:true, steps:[], javascript_errors:[]};
  let page, browser;
  const mark = s => { trace.steps.push(s); console.log(s); };
  try {
    for (let attempt=0; attempt<150; attempt++) {
      assert.equal(app.exitCode,null,'the EXE exited before its window appeared');
      try {
        const resp = await fetch('http://127.0.0.1:'+port+'/json/version');
        if (resp.ok) { trace.webview_version=(await resp.json()).Browser; break; }
      } catch {}
      await delay(350);
    }
    browser = await chromium.connectOverCDP('http://127.0.0.1:'+port,{timeout:15000});
    const context = browser.contexts()[0];
    for (let attempt=0; attempt<100; attempt++) {
      page = context.pages().find(p=>/^http:\/\/127\.0\.0\.1:\d+\//.test(p.url()));
      if (page) break;
      await delay(200);
    }
    assert(page,'could not find the native WebView2 application page');
    page.setDefaultTimeout(18000);
    page.on('pageerror', error=>trace.javascript_errors.push(error.message));
    const intakeRequests=[];
    page.on('response',response=>{
      const url=new URL(response.url());
      if(url.pathname.endsWith('/import/litdesk')) intakeRequests.push([url.pathname.split('/').pop(),response.status()]);
    });
    trace.handoff_responses=intakeRequests;
    await page.waitForFunction(()=>typeof window.pywebview?.api?.pick_directory==='function');
    await page.evaluate(()=>{
      window.acceptanceToasts=[];
      new MutationObserver(()=>window.acceptanceToasts.push(document.querySelector('#toastStack').innerText))
        .observe(document.querySelector('#toastStack'),{childList:true});
    });
    const loc = sel => page.locator(sel);
    const click = sel => loc(sel).click();
    const wait = (sel,text) => loc(sel).filter({hasText:text}).first().waitFor();
    const shot = name => page.screenshot({path:path.join(evidence,name+'.png')});
    async function picker(button, selection) {
      await click(button);
      await run(powershell,['-NoProfile','-File',path.join(__dirname,'release_window_picker.ps1'),
        '-OwnerProcess',String(app.pid),'-Selection',selection],{windowsHide:true,timeout:35000});
      console.log('已选择 '+path.basename(selection));
    }
    await wait('#modalTitle','1/3');
    await loc('#obDir').fill(workspace);
    await shot('01_首次引导');
    await click('#obForward');
    await wait('#modalTitle','2/3');
    await click('#obForward');
    await wait('#modalTitle','3/3');
    await wait('#obPdf','正常');
    await shot('02_PDF环境诊断');
    await click('#obForward');
    await loc('#modalBackdrop').waitFor({state:'hidden'});
    mark('完成三步引导，内置 PDF 引擎正常');
    await click('[data-view=intake]');
    await click('#createFirst');
    await loc('#projectName').fill('里程碑5真机验收');
    await click('#dialogConfirm');
    await picker('#importLitDeskBtn',path.join(source,'交接'));
    await wait('#modalBox','6 条文献');
    await click('#dialogConfirm');
    await wait('.stat-card:first-child .stat-val','6');
    await click('#completeManualBtn');
    await click('#dialogConfirm');
    await loc('#completeManualBtn:disabled').waitFor();
    mark('建项并导入独立交接包，收口剩余正文');
    await click('[data-view=delivery]');
    await wait('#deliveryOriginal','绑定全量');
    await loc('#exportZipBtn:disabled').waitFor();
    await shot('03_待绑定全量原表');
    await picker('#deliveryOriginal',path.join(source,'合成分工表.xlsx'));
    await wait('.project-actions .hint','分工表');
    mark('从交付页绑定全量原始工作簿');
    await click('[data-view=screen]');
    for (let n=1;n<=6;n++) {
      await wait('#evidence .review-head .hint','#'+n);
      if (n===1) {
        await loc('#pdfStage img').first().waitFor();
        await page.waitForFunction(()=>document.querySelector('#pdfStage img')?.naturalWidth>100);
        await loc('#noteInput').fill('交付备注');
        await loc('#syncNoteChk').check();
        await shot('04_正文渲染与裁决');
      }
      if (n===4) {
        await loc('#noteInput').fill('内部备注');
        await click('#btnExclude');
        await click('[data-tag=X02]'); await click('[data-tag=X08]');
        await click('#confirmExcludeBtn');
      } else if (n===5) {
        await loc('#noteInput').fill('随机分配方式待确认'); await click('#btnPending');
      } else {
        await click('#btnInclude');
      }
      await wait('#reviewCount','已审 '+n+' / 6');
    }
    mark('完成六篇裁决，PDFium 在原生窗口显示实际页面');
    await click('[data-view=supplements]');
    const cases = [
      ['case-1',[['疗效.csv','results'],['混合.txt','mixed'],['方案.txt','non_result']]],
      ['case-2',[['疗效.csv','results']]], ['case-3',[['方案.txt','non_result']]]
    ];
    for (const [sid,materials] of cases) {
      await click('#suppQueue [data-sid="'+sid+'"]');
      await wait('#suppDetail h2','cohort '+sid.slice(-1));
      for (const [name,kind] of materials) {
        await picker('#suppAddFileBtn',path.join(source,name));
        const row=loc('#suppInventory .check-row').filter({hasText:name});
        await row.locator('[data-review]').click();
        await click('[data-choice="'+kind+'"]');
        await row.filter({hasText:'人工确认'}).waitFor();
      }
    }
    await click('#suppQueue [data-sid="case-6"]');
    await wait('#suppDetail h2','cohort 6');
    await click('[data-missing=article]');
    await click('[data-choice="无机构访问权限"]');
    await wait('#suppInventory','无法取得 · 无机构访问权限');
    await click('#suppQueue [data-sid="case-1"]');
    await wait('#suppDetail h2','cohort 1');
    await loc('#suppInventory').scrollIntoViewIfNeeded();
    await shot('05_附件判读');
    mark('补传并判读五份附件，登记一个无法取得的附件');
    await click('[data-view=delivery]');
    await loc('#exportZipBtn:enabled').waitFor();
    assert.equal(await loc('.check-row .status-dot.ok').count(),4);
    await shot('06_导出体检');
    await loc('.delivery-tree').scrollIntoViewIfNeeded();
    await shot('07_目录与回填预览');
    await click('#exportZipBtn');
    await loc('[data-submit]').waitFor();
    assert(!(await loc('[data-submit]').isDisabled()));
    await click('[data-submit]');
    await wait('#modalTitle','登记已实际提交');
    await click('#dialogConfirm');
    await loc('#modalBackdrop').waitFor({state:'hidden'});
    await wait('.stat-val','已实际提交');
    await loc('[data-open]').scrollIntoViewIfNeeded();
    await shot('08_已实际提交');
    mark('四项体检通过，从窗口导出并确认提交');
    assert.deepEqual(trace.javascript_errors,[]);
    fs.writeFileSync(path.join(evidence,'窗口回执.json'),JSON.stringify(trace,null,2));
  } catch(error) {
    if(page) {
      try {
        await page.screenshot({path:path.join(temporary,'失败窗口.png'),timeout:5000});
        console.error((await page.locator('body').innerText({timeout:3000})).slice(-2400));
        console.error(await page.evaluate(()=>window.acceptanceToasts));
        console.error(trace.handoff_responses);
      } catch {}
    }
    throw error;
  } finally {
    if (browser) await browser.close().catch(()=>{});
    if (app.exitCode===null) {
      await run(powershell,['-NoProfile','-Command','(Get-Process -Id '+app.pid+').CloseMainWindow()'],{windowsHide:true}).catch(()=>{});
      for(let i=0; i<30 && app.exitCode===null; i++) await delay(150);
      if(app.exitCode===null) app.kill();
    }
  }
}

exercise().catch(error=>{console.error(error.message); process.exitCode=1;});
