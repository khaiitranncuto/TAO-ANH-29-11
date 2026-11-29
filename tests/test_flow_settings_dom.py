"""Browser regressions for Flow's Angular settings and complete prompt input."""
import os
from pathlib import Path
import unittest

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


class FlowSettingsDomTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        try:
            executable = Path(os.environ.get('PROGRAMFILES', 'C:/Program Files')) / 'Google/Chrome/Application/chrome.exe'
            cls.browser = cls.pw.chromium.launch(**({'executable_path': str(executable)} if executable.exists() else {}), headless=True)
        except Exception as exc:
            cls.pw.stop()
            raise unittest.SkipTest(f'Chromium unavailable: {exc}')

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={'width': 1100, 'height': 800})

    def tearDown(self):
        self.page.close()

    def test_angular_menu_delayed_mount_and_unrelated_output_ids(self):
        self.page.set_content('''<style>
        #composer {position:absolute;top:520px;width:700px;height:170px}
        [contenteditable] {width:650px;height:80px;border:1px solid}
        flow-prompt-box-settings {display:block;position:absolute;top:30px;left:50px;width:400px;height:400px;background:white}
        button {min-width:70px;height:38px} .models {position:absolute;top:180px;left:470px;width:240px;background:white}
        </style><div id="composer"><div role="textbox" contenteditable="true"></div>
        <button class="settings-trigger-button">Nano Banana 2 Lite crop_16_9 x2</button>
        <button class="generate-icon-button">arrow_forward</button></div>''')
        self.page.evaluate('''() => {
          let model='Nano Banana 2 Lite', aspect='16:9', count=2;
          const trigger=document.querySelector('.settings-trigger-button');
          window.menuOpens=0;
          const update=()=>trigger.textContent=`${model} ${aspect} x${count}`;
          trigger.onclick=()=>setTimeout(()=>{
            window.menuOpens++;
            const panel=document.createElement('flow-prompt-box-settings');
            panel.innerHTML=`<button role="radio" aria-checked="true">image</button>
              <button role="radio" aria-checked="false">video</button>
              <button role="radio" data-aspect="16:9">crop_16_9 16:9</button>
              <button role="radio" data-aspect="9:16">crop_9_16 9:16</button>
              <button class="model-dropdown">${model} arrow_drop_down</button>`;
            for(let n=1;n<=4;n++) panel.innerHTML+=`<button role="radio" data-count="${n}" id="mat-button-toggle-${n+12}-button">x${n}</button>`;
            const mark=()=>{
              panel.querySelectorAll('[data-count]').forEach(e=>e.setAttribute('aria-checked',+e.dataset.count===count));
              panel.querySelectorAll('[data-aspect]').forEach(e=>e.setAttribute('aria-checked',e.dataset.aspect===aspect));
              update();
            };
            panel.querySelectorAll('[data-count]').forEach(e=>e.onclick=()=>{count=+e.dataset.count;mark()});
            panel.querySelectorAll('[data-aspect]').forEach(e=>e.onclick=()=>{aspect=e.dataset.aspect;mark()});
            panel.querySelector('.model-dropdown').onclick=()=>{
              const menu=document.createElement('div');menu.className='models';menu.setAttribute('role','menu');
              for(const name of ['Nano Banana 2 Lite','Nano Banana Pro']){
                const e=document.createElement('button');e.setAttribute('role','menuitem');e.textContent=name;
                e.onclick=()=>{model=name;panel.querySelector('.model-dropdown').textContent=name+' arrow_drop_down';update();menu.remove()};menu.append(e);
              }
              document.body.append(menu);
            };
            document.body.append(panel);mark();
          },650);
          window.chrome={runtime:{onMessage:{addListener(){}},connect(){
            let receive;
            return {onMessage:{addListener(fn){receive=fn}},onDisconnect:{addListener(){}},postMessage(msg){
              if(msg.type==='FLOW_NATIVE_CLICK') document.elementFromPoint(msg.payload.point.x,msg.payload.point.y).click();
              if(msg.type==='FLOW_NATIVE_ESCAPE') document.querySelector('flow-prompt-box-settings')?.remove();
              setTimeout(()=>receive({requestId:msg.requestId,result:{ok:true}}),0);
            }};
          }}};
        }''')
        source = (ROOT / 'flow_extension/flow-content.js').read_text(encoding='utf-8')
        source = source.rsplit('})();', 1)[0] + 'window.testConfigure = configureSettings;})();'
        self.page.evaluate(source)
        result = self.page.evaluate("() => testConfigure({model:'nano-banana-pro',aspectRatio:'9:16',outputCount:1})")
        self.assertTrue(result['ok'])
        self.assertEqual(self.page.locator('.settings-trigger-button').inner_text(), 'Nano Banana Pro 9:16 x1')
        self.assertEqual(self.page.locator('flow-prompt-box-settings').count(), 0)
        cached = self.page.evaluate("() => testConfigure({model:'nano-banana-pro',aspectRatio:'9:16',outputCount:1})")
        self.assertTrue(cached['cached'])
        # Flow sometimes displays only the model after closing the menu.
        self.page.evaluate("document.querySelector('.settings-trigger-button').textContent='Nano Banana Pro'")
        cached = self.page.evaluate("() => testConfigure({model:'nano-banana-pro',aspectRatio:'9:16',outputCount:1})")
        self.assertTrue(cached['cached'])
        self.assertEqual(self.page.evaluate('menuOpens'), 1)
        self.page.evaluate("{const box=document.querySelector('[contenteditable]');box.replaceWith(box.cloneNode(true))}")
        replaced = self.page.evaluate("() => testConfigure({model:'nano-banana-pro',aspectRatio:'9:16',outputCount:1})")
        self.assertTrue(replaced['cached'])
        self.assertEqual(self.page.evaluate('menuOpens'), 1)
        # Manual settings edits invalidate the verified cache.
        self.page.locator('.settings-trigger-button').click()
        self.page.wait_for_selector('flow-prompt-box-settings')
        self.page.locator('[data-count="2"]').click()
        result = self.page.evaluate("() => testConfigure({model:'nano-banana-pro',aspectRatio:'9:16',outputCount:1})")
        self.assertNotIn('cached', result)
        self.assertIn('x1', self.page.locator('.settings-trigger-button').inner_text())

    def test_setting_click_uses_exposed_part_and_rejects_full_cover(self):
        self.page.set_content('''<button id="option" style="position:fixed;left:100px;top:100px;width:200px;height:60px">x1</button>
          <div id="cover" style="position:fixed;left:175px;top:100px;width:50px;height:60px;background:red"></div>''')
        self.page.evaluate('''() => {
          window.clicks=0;document.querySelector('#option').onclick=()=>clicks++;
          window.chrome={runtime:{onMessage:{addListener(){}},connect(){let receive;
            return {onMessage:{addListener(fn){receive=fn}},onDisconnect:{addListener(){}},postMessage(msg){
              if(msg.type==='FLOW_NATIVE_CLICK')document.elementFromPoint(msg.payload.point.x,msg.payload.point.y).click();
              setTimeout(()=>receive({requestId:msg.requestId,result:{ok:true}}),0);
            }};
          }}};
        }''')
        source = (ROOT / 'flow_extension/flow-content.js').read_text(encoding='utf-8')
        source = source.rsplit('})();', 1)[0] + 'window.testClick=settingClick;})();'
        self.page.evaluate(source)
        self.assertTrue(self.page.evaluate("()=>testClick(document.querySelector('#option'))"))
        self.assertEqual(self.page.evaluate('clicks'), 1)
        self.page.evaluate("Object.assign(document.querySelector('#cover').style,{left:'100px',width:'200px'})")
        error = self.page.evaluate("async()=>{try{await testClick(document.querySelector('#option'))}catch(e){return e.message}}")
        self.assertIn('covered', error)
        self.assertEqual(self.page.evaluate('clicks'), 1)

    def test_prompt_probe_rejects_partial_text_and_accepts_paragraphs(self):
        self.page.set_content('''<div style="width:600px;height:200px"><div contenteditable="true" role="textbox" style="width:500px;height:100px"><p>First sentence.</p><p>Second sentence.</p></div><button>Options</button><button class="generate-icon-button">arrow_forward</button></div>''')
        source = (ROOT / 'flow_extension/background.js').read_text(encoding='utf-8')
        probe = source[source.index('function generateProbeExpression('):source.index('async function probeGenerate(')]
        self.page.evaluate('(() => {' + probe + ';window.testProbe=generateProbeExpression;})()')
        result = self.page.evaluate("() => eval(testProbe(true, 'First sentence.\\nSecond sentence.'))")
        self.assertTrue(result['promptMatches'])
        result = self.page.evaluate("() => eval(testProbe(true, 'First sentence.\\nSecond sentence. Missing ending.'))")
        self.assertFalse(result['promptMatches'])

    def test_long_scrolled_prompt_uses_visible_editor_coordinates(self):
        self.page.set_content('''<div style="position:absolute;top:400px;width:600px;height:300px">
        <div id="scroll" style="height:160px;overflow:auto"><div contenteditable="true" role="textbox" style="min-height:3000px;width:500px">Long prompt</div></div>
        <button>Options</button><button class="generate-icon-button">arrow_forward</button></div>''')
        self.page.evaluate("document.querySelector('#scroll').scrollTop=3000")
        source = (ROOT / 'flow_extension/background.js').read_text(encoding='utf-8')
        probe = source[source.index('function generateProbeExpression('):source.index('async function probeGenerate(')]
        self.page.evaluate('(() => {' + probe + ';window.testProbe=generateProbeExpression;})()')
        result = self.page.evaluate("() => eval(testProbe(false))")
        point = result['editorPoint']
        self.assertGreater(point['y'], 400)
        self.assertLess(point['y'], 560)
        self.assertTrue(self.page.evaluate("p=>!!document.elementFromPoint(p.x,p.y).closest('[contenteditable=true]')", point))


if __name__ == '__main__':
    unittest.main()
