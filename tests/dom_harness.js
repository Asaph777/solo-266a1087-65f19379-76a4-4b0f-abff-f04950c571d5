/* 极简 DOM 桩：加载 index.html 的真实内联脚本，模拟点击与 fetch，
   验证前端事件绑定、请求组装与结果渲染（无需浏览器二进制）。 */
const fs = require("fs");
const assert = require("assert");

const html = fs.readFileSync("app/templates/index.html", "utf8");
const script = html.match(/<script>([\s\S]*)<\/script>/)[1];

const elements = {};
function makeEl(id) {
  const el = {
    id, _value: "", className: "", innerHTML: "", textContent: "",
    listeners: {},
    addEventListener(ev, fn) { this.listeners[ev] = fn; },
  };
  // 浏览器中 input.value 赋值时会隐式转成字符串
  Object.defineProperty(el, "value", {
    get() { return el._value; },
    set(v) { el._value = v == null ? "" : String(v); },
  });
  // classList 必须是对象自身的稳定属性，方法内通过 this 操作同一个 el
  el.classList = {
    remove(c) { el.className = el.className.split(" ").filter(x => x && x !== c).join(" "); },
    add(c) { if (!el.className.split(" ").includes(c)) el.className = (el.className + " " + c).trim(); },
  };
  return el;
}
// 预解析 HTML 中所有带 id 的元素，input 的 value 取标签属性作为默认值
for (const m of html.matchAll(/<(?:input|button|div|p|h2|span)[^>]*\bid="([^"]+)"([^>]*)>/g)) {
  const el = makeEl(m[1]);
  const v = m[2].match(/value="([^"]*)"/);
  if (v) el.value = v[1];          // 仅有 value 属性的 input 才设置默认值
  elements[m[1]] = el;
}
// 预置按钮文本等非 input 元素的默认 value 不影响逻辑
void elements;
global.document = {
  getElementById(id) { return elements[id] || (elements[id] = makeEl(id)); },
};
let lastFetch = null;
global.fetch = async (url, opts) => {
  lastFetch = { url, body: JSON.parse(opts.body) };
  return {
    status: 200,
    async json() { return global.__mockResp; },
  };
};

eval(script);

// 初始默认值与按钮绑定检查
const required = ["capacity","send_rate","drain_rate","delay","arrivals",
  "btn-search","btn-trial","btn-example-ok","btn-example-fail","btn-example-r0",
  "btn-example-reported",
  "result-panel","replay-panel","result-banner","result-body","replay-body","trial-body","errors"];
for (const id of required) assert.ok(elements[id], `缺少元素 ${id}`);
assert.strictEqual(elements.capacity.value, "8");
assert.strictEqual(typeof elements["btn-search"].listeners.click, "function");
console.log("✓ 页面脚本加载成功，默认值与按钮事件绑定齐全");

// 模拟「自动搜索」成功响应
elements.capacity.value = "8";
elements.send_rate.value = "3";
elements.drain_rate.value = "1";
elements.delay.value = "2";
elements.arrivals.value = "4,6,0,0,0,0";
global.__mockResp = {
  ok: true, feasible: true, L: 0, H: 1, feasible_H: [1,2,3,4,5,6,7,8],
  min_capacity_needed: 7,
  result: {
    feasible: true, dropped: 0, peak_queue: 7, pause_events: 1,
    last_dequeue_tick: 12, horizon: 14, overflow_tick: null, reason: null,
    params: { C:8,S:3,R:1,D:2,L:0,H:1 },
    replay: [
      {tick:1,sig_in:"",up_paused:false,new_in:4,up_backlog_before:0,up_offered:4,up_sent:3,
       up_backlog_after:1,in_flight_after:3,link_in:0,q_before_in:0,dropped:0,q_after_in:0,
       deq:0,q_after_deq:0,emit:"",emit_due:null},
      {tick:3,sig_in:"",up_paused:false,new_in:0,up_backlog_before:1,up_offered:1,up_sent:1,
       up_backlog_after:0,in_flight_after:4,link_in:3,q_before_in:2,dropped:0,q_after_in:5,
       deq:1,q_after_deq:2,emit:"PAUSE",emit_due:5},
    ],
  },
};
(async () => {
  await elements["btn-search"].listeners.click();
  assert.strictEqual(lastFetch.url, "/api/search");
  assert.deepStrictEqual(lastFetch.body, {capacity:"8",send_rate:"3",drain_rate:"1",delay:"2",arrivals:"4,6,0,0,0,0"});
  assert.ok(elements["result-banner"].innerHTML.includes("找到无损水线"));
  assert.ok(elements["result-body"].innerHTML.includes("队列峰值"));
  assert.ok(elements["replay-body"].innerHTML.includes("<table>"));
  assert.ok(elements["replay-body"].innerHTML.includes('tag pause">PAUSE'));
  assert.ok(elements["result-panel"].className.includes("hidden") === false);
  assert.strictEqual(elements.trial_H.value, "1");  // 自动结果回填手动试配
  console.log("✓ 有解响应：指标卡、PAUSE 标签、回放表格渲染正确，水线回填手动表单");

  // 模拟无解响应
  global.__mockResp = {
    ok: true, feasible: false, reason: "不存在无损水线：最小无损队列峰值为 7 帧，而容量只有 5 帧。",
    min_capacity_needed: 7,
    failure: {
      feasible: false, dropped: 2, peak_queue: 5, pause_events: 1,
      last_dequeue_tick: 5, horizon: 5, overflow_tick: 5, reason: "x",
      params: { C:5,S:3,R:1,D:2,L:0,H:1 },
      replay: [{tick:5,sig_in:"PAUSE",up_paused:true,new_in:0,up_backlog_before:0,up_offered:0,
        up_sent:0,up_backlog_after:0,in_flight_after:1,link_in:3,q_before_in:4,dropped:2,
        q_after_in:5,deq:1,q_after_deq:4,emit:"",emit_due:null}],
    },
  };
  await elements["btn-search"].listeners.click();
  assert.ok(elements["result-banner"].innerHTML.includes("无解"));
  assert.ok(elements["result-banner"].innerHTML.includes("7 帧"));
  assert.ok(elements["replay-body"].innerHTML.includes('class="drop"'));
  assert.ok(elements["result-body"].innerHTML.includes("累计丢帧"));
  console.log("✓ 无解响应：失败横幅、原因文案、丢帧红行回放渲染正确");

  // 模拟题述误报场景的真实修复响应：C=9 下唯一可行 H=2，最大可行 L=1，最小容量 9
  elements.capacity.value = "9";
  elements.send_rate.value = "7";
  elements.drain_rate.value = "1";
  elements.delay.value = "2";
  elements.arrivals.value = "3,1,0,3,11";
  global.__mockResp = {
    ok: true, feasible: true, L: 1, H: 2,
    feasible_H: [2],
    feasible_pairs: [{H: 2, L: 1}],
    min_capacity_needed: 9, min_capacity_exact: true,
    trace_classes: 6, trace_shared: 39,
    result: {
      feasible: true, dropped: 0, peak_queue: 9, pause_events: 3,
      last_dequeue_tick: 20, horizon: 21, overflow_tick: null, reason: null,
      params: { C:9,S:7,R:1,D:2,L:1,H:2 },
      replay: [
        {tick:3,sig_in:"",up_paused:false,new_in:0,up_backlog_before:0,up_offered:0,up_sent:0,
         up_backlog_after:0,in_flight_after:1,link_in:3,q_before_in:0,dropped:0,q_after_in:3,
         deq:1,q_after_deq:2,emit:"PAUSE",emit_due:5},
        {tick:5,sig_in:"PAUSE",up_paused:true,new_in:11,up_backlog_before:0,up_offered:11,up_sent:0,
         up_backlog_after:11,in_flight_after:3,link_in:0,q_before_in:2,dropped:0,q_after_in:2,
         deq:1,q_after_deq:1,emit:"RESUME",emit_due:7},
        {tick:12,sig_in:"",up_paused:true,new_in:0,up_backlog_before:0,up_offered:0,up_sent:0,
         up_backlog_after:0,in_flight_after:4,link_in:4,q_before_in:5,dropped:0,q_after_in:9,
         deq:1,q_after_deq:8,emit:"",emit_due:null},
      ],
    },
  };
  await elements["btn-search"].listeners.click();
  assert.strictEqual(lastFetch.body.capacity, "9");
  assert.strictEqual(lastFetch.body.arrivals, "3,1,0,3,11");
  assert.ok(elements["result-banner"].innerHTML.includes("推荐 (L, H) = (1, 2)"));
  assert.ok(elements["result-banner"].innerHTML.includes("最小容量为 <b>9</b> 帧"));
  assert.ok(elements["result-body"].innerHTML.includes('class="chip" data-H="2" data-L="1"'));
  assert.ok(elements["result-body"].innerHTML.includes("H=2"));
  assert.ok(elements["replay-body"].innerHTML.includes("<table>"));
  assert.ok(elements["replay-body"].innerHTML.includes("<b>12</b>"));
  assert.ok(elements["replay-body"].innerHTML.includes('tag pause">PAUSE'));
  assert.strictEqual(elements.trial_L.value, "1");
  assert.strictEqual(elements.trial_H.value, "2");
  // 芯片事件委托处理器在无真实 DOM 的桩上也不应抛错
  elements["result-body"].listeners.click({ target: { closest: () => null } });
  console.log("✓ 题述 C=9 误报场景：推荐 (L=1,H=2)、可行 H 芯片、容量提示 9 帧与回放渲染正确");

  // 模拟 400 校验错误
  global.fetch = async () => ({ status:400, async json(){ return {ok:false, errors:["参数 delay 必须在 [1, 100000] 之间"]}; }});
  await elements["btn-search"].listeners.click();
  assert.ok(elements.errors.innerHTML.includes("输入有误"));
  assert.ok(elements.errors.innerHTML.includes("delay"));
  console.log("✓ 400 错误横幅渲染正确");

  // 示例按钮填充
  elements["btn-example-reported"].listeners.click();
  assert.strictEqual(elements.capacity.value, "9");
  assert.strictEqual(elements.send_rate.value, "7");
  assert.strictEqual(elements.drain_rate.value, "1");
  assert.strictEqual(elements.delay.value, "2");
  assert.strictEqual(elements.arrivals.value, "3,1,0,3,11");
  console.log("✓ 题述误报场景示例按钮填充正确");
  elements["btn-example-fail"].listeners.click();
  assert.strictEqual(elements.capacity.value, "5");
  assert.strictEqual(elements.arrivals.value, "10,0,0,0,0,0");
  elements["btn-example-r0"].listeners.click();
  assert.strictEqual(elements.drain_rate.value, "0");
  console.log("✓ 有解/无解/R=0 示例按钮填充正确");

  // 手动试配按钮
  global.fetch = async (url, opts) => {
    lastFetch = { url, body: JSON.parse(opts.body) };
    return { status:200, async json(){ return global.__mockTrial; }};
  };
  elements.trial_L.value = "0"; elements.trial_H.value = "3";
  global.__mockTrial = { ok:true, result: {
    feasible:true, dropped:0, peak_queue:7, pause_events:1, last_dequeue_tick:12,
    horizon:14, overflow_tick:null, reason:null,
    params:{C:8,S:3,R:1,D:2,L:0,H:3}, replay:[] }};
  await elements["btn-trial"].listeners.click();
  assert.strictEqual(lastFetch.url, "/api/trial");
  assert.strictEqual(lastFetch.body.high_watermark, "3");
  assert.ok(elements["trial-body"].innerHTML.includes("无损出队"));
  console.log("✓ 手动试配：请求带水线参数，结果渲染正确");

  console.log("\n前端 DOM 逻辑测试全部通过。");
})().catch(e => { console.error("FAIL:", e.message); process.exit(1); });
