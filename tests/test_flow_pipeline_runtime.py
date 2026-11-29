"""Exercise worker recovery and result decisions with a deterministic clock."""
from pathlib import Path
import unittest

import tests.test_flow_settings_dom as dom


class FlowPipelineRuntimeTests(unittest.TestCase):
    setUpClass = classmethod(dom.FlowSettingsDomTests.setUpClass.__func__)
    tearDownClass = classmethod(dom.FlowSettingsDomTests.tearDownClass.__func__)
    setUp = dom.FlowSettingsDomTests.setUp
    tearDown = dom.FlowSettingsDomTests.tearDown

    def boot(self, records=None, snapshot=None, download=None, snapshot_after=None):
        source = (Path(__file__).resolve().parents[1] / 'flow_extension/background.js').read_text(encoding='utf-8')
        source = source.replace('const wait = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));',
                                'const wait = async milliseconds => { clock += milliseconds; };')
        self.page.evaluate('''args => {
          let clock=100000;
          const Date={now:()=>clock};
          const store={flowPipelineLedger:args.records};
          const metrics={input:0,downloads:0,reports:[]};
          const event={addListener(){},removeListener(){}};
          const chrome={runtime:{onMessage:event,onConnect:event},
            storage:{session:{get:async()=>structuredClone(store),set:async data=>Object.assign(store,structuredClone(data))}},
            tabs:{onRemoved:event,sendMessage(id,message,callback){callback({ok:true,snapshot:
              args.snapshot_after && clock>=args.snapshot_after.at ? args.snapshot_after.snapshot : args.snapshot})}},
            debugger:{onDetach:event,attach(t,v,cb){cb()},detach(t,cb){cb()},sendCommand(t,method,p,cb){if(method.startsWith('Input.'))metrics.input++;cb({})}},
            downloads:{onChanged:event,download:async()=>{metrics.downloads++;return 7},cancel:async()=>{},
              search(q,cb){cb([args.download||{state:'complete',filename:'C:/test/result.png'}])}}
          };
          const fetch=async(url,data)=>{metrics.reports.push(JSON.parse(data.body));return {ok:true}};
          eval(args.source+`;window.runtimeHooks={ready:taskStoreReady,tasks:pipelineTasks,inspect:inspectFlowProgress,
            fresh:freshValues,download:waitForDownload,metrics,store,tick:ms=>{clock+=ms},
            flush:async()=>{for(let i=0;i<2000;i++)await Promise.resolve()}};`);
        }''', {'source': source, 'records': records or [], 'snapshot': snapshot or {}, 'download': download,
               'snapshot_after': snapshot_after})
        self.page.evaluate('async()=>{await runtimeHooks.ready;await runtimeHooks.flush()}')

    def test_only_new_warning_instances_stop_monitoring(self):
        self.boot()
        value = self.page.evaluate('''()=>{
          const task={baseline:{sourceWarnings:['old warning'],resultKeys:[],errorKeys:[]},submittedAt:100000};
          const p={firstSeen:{},errorSignature:'',errorSince:null,readySince:null};
          const old=runtimeHooks.inspect(task,{sourceWarnings:['old warning']},p,101000);
          const added=runtimeHooks.inspect(task,{sourceWarnings:['old warning','old warning']},p,102000);
          return {old,added};
        }''')
        self.assertNotIn('error', value['old'])
        self.assertEqual(value['added']['code'], 'FLOW_ABNORMAL_ACTIVITY')
        self.assertFalse(value['added']['retrySafe'])

    def test_taskbar_native_input_does_not_move_window_offscreen(self):
        source = (Path(__file__).resolve().parents[1] / 'flow_extension/background.js').read_text(encoding='utf-8')
        helper = source[source.index('async function activateFlowTabForNative('):source.index('async function mouseClick(')]
        result = self.page.evaluate('''async source=>{
          const updates=[];
          const chrome={tabs:{get:async()=>({windowId:7}),update:async()=>{}},
            windows:{get:async()=>({state:'normal'}),update:async(id,settings)=>updates.push(settings)}};
          const wait=async()=>{};
          eval(source+';window.testActivate=activateFlowTabForNative');
          await testActivate(3,'minimized_taskbar');
          const taskbar=updates.splice(0);
          await testActivate(3,'hidden_desktop');
          return {taskbar,hidden:updates};
        }''', helper)
        self.assertEqual(result['taskbar'], [{'state': 'minimized', 'focused': False}])
        self.assertEqual(result['hidden'], [])

    def test_obsolete_port_disconnect_does_not_clear_replacement(self):
        source = (Path(__file__).resolve().parents[1] / 'flow_extension/flow-content.js').read_text(encoding='utf-8')
        source = source[:source.index('  const visible =')]
        source += '''window.portHooks={connect:ensureNativePort,request:nativeRequest,
          reset:()=>{nativePort=null},current:()=>nativePort};})();'''
        self.page.evaluate('''() => {
          window.testPorts=[];
          window.chrome={runtime:{connect(){
            const port={onMessage:{addListener(fn){port.receive=fn}},
              onDisconnect:{addListener(fn){port.disconnect=fn}},postMessage(msg){port.last=msg}};
            testPorts.push(port);return port;
          }}};
        }''')
        self.page.evaluate(source)
        result = self.page.evaluate('''async()=>{
          portHooks.connect();portHooks.reset();
          const request=portHooks.request('FLOW_PIPELINE_STATUS',{},1000);
          testPorts[0].disconnect();
          const intact=portHooks.current()===testPorts[1];
          testPorts[1].receive({requestId:testPorts[1].last.requestId,result:{ok:true}});
          return {intact,result:await request};
        }''')
        self.assertTrue(result['intact'])
        self.assertTrue(result['result']['ok'])

    def test_transient_error_waits_and_stable_image_wins(self):
        self.boot()
        value = self.page.evaluate('''()=>{
          const task={baseline:{},expectedCount:1,submittedAt:100000};
          const p={firstSeen:{},errorSignature:'',errorSince:null,readySince:null};
          const error={errorKeys:['failed'],results:[],busy:false};
          runtimeHooks.inspect(task,error,p,101000);
          const early=runtimeHooks.inspect(task,error,p,105000);
          const failed=runtimeHooks.inspect(task,error,p,127000);
          const image={...error,results:[{key:'fresh',url:'https://example.test/image',loading:false}]};
          runtimeHooks.inspect(task,image,p,130000);
          runtimeHooks.inspect(task,image,p,141000);
          const done=runtimeHooks.inspect(task,image,p,151000);
          return {early,failed,done};
        }''')
        self.assertNotIn('error', value['early'])
        self.assertEqual(value['failed']['code'], 'FLOW_GENERATION_FAILED')
        self.assertEqual(value['done']['results'][0]['key'], 'fresh')

    def test_restart_resumes_harvest_without_another_generate(self):
        task = {'taskId': 'recover', 'tabId': 4, 'state': 'generating', 'submitted': True,
                'submissionIntent': True, 'submittedAt': 90000, 'baseline': {},
                'callbackToken': 'local-token', 'expectedCount': 1, 'timeoutMs': 300000}
        self.boot([task], {'results': [{'key': 'new', 'url': 'https://example.test/new'}], 'busy': False})
        result = self.page.evaluate('''()=>({task:runtimeHooks.tasks.get('recover'),metrics:runtimeHooks.metrics,
          saved:runtimeHooks.store.flowPipelineLedger})''')
        self.assertEqual(result['task']['state'], 'done')
        self.assertEqual(result['metrics']['input'], 0)
        self.assertEqual(result['metrics']['downloads'], 1)
        self.assertTrue(result['metrics']['reports'])
        self.assertNotIn('prompt', result['saved'][0])

    def test_restart_before_generate_is_safe_to_retry(self):
        self.boot([{'taskId': 'pre-input', 'tabId': 2, 'state': 'configuring', 'submitted': False}])
        result = self.page.evaluate("()=>runtimeHooks.tasks.get('pre-input')")
        self.assertEqual(result['code'], 'FLOW_WORKER_RESTARTED')
        self.assertTrue(result['retrySafe'])

    def test_slow_generation_gets_bounded_grace_without_resubmitting(self):
        task = {'taskId': 'slow', 'tabId': 4, 'state': 'generating', 'submitted': True,
                'submissionIntent': True, 'submittedAt': 100000, 'timeoutMs': 60000,
                'baseline': {}, 'expectedCount': 1}
        self.boot([task], {'busy': True, 'results': []}, snapshot_after={
            'at': 170000, 'snapshot': {'busy': False, 'results': [
                {'key': 'late', 'url': 'https://example.test/late'}]}})
        result = self.page.evaluate("()=>({task:runtimeHooks.tasks.get('slow'),metrics:runtimeHooks.metrics})")
        self.assertEqual(result['task']['state'], 'done')
        self.assertEqual(result['metrics']['input'], 0)
        self.assertEqual(result['metrics']['downloads'], 1)

    def test_busy_forever_still_times_out_without_resubmitting(self):
        task = {'taskId': 'stuck', 'tabId': 4, 'state': 'generating', 'submitted': True,
                'submissionIntent': True, 'submittedAt': 100000, 'timeoutMs': 60000, 'baseline': {}}
        self.boot([task], {'busy': True, 'results': []})
        result = self.page.evaluate("()=>({task:runtimeHooks.tasks.get('stuck'),metrics:runtimeHooks.metrics})")
        self.assertEqual(result['task']['code'], 'FLOW_PIPELINE_TIMEOUT')
        self.assertFalse(result['task']['retrySafe'])
        self.assertEqual(result['metrics']['input'], 0)

    def test_restart_during_download_uses_saved_results_after_page_navigation(self):
        task = {'taskId': 'saved-image', 'tabId': 4, 'state': 'downloading',
                'submitted': True, 'submittedAt': 1, 'timeoutMs': 60000,
                'pendingResults': [{'key': 'captured', 'url': 'https://example.test/image'}]}
        self.boot([task], {'results': [], 'busy': False})
        result = self.page.evaluate("()=>({task:runtimeHooks.tasks.get('saved-image'),metrics:runtimeHooks.metrics})")
        self.assertEqual(result['task']['state'], 'done')
        self.assertEqual(result['metrics']['input'], 0)
        self.assertEqual(result['metrics']['downloads'], 1)
        self.assertEqual(result['task']['pendingResults'], [])

    def test_fast_completed_download_does_not_wait_for_a_missed_event(self):
        self.boot()
        result = self.page.evaluate('async()=>await runtimeHooks.download(7,50)')
        self.assertEqual(result['filename'], 'C:/test/result.png')

    def test_complete_bytes_without_filename_use_page_export(self):
        self.boot(download={'state': 'in_progress', 'danger': 'safe', 'filename': '',
                            'bytesReceived': 64000, 'totalBytes': 64000})
        result = self.page.evaluate('''async()=>{
          const pending=runtimeHooks.download(7,3000).catch(error=>error.message);
          runtimeHooks.tick(6000);return await pending;
        }''')
        self.assertIn('use page export', result)


if __name__ == '__main__':
    unittest.main()
