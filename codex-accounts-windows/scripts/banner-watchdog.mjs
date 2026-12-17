// banner-watchdog.mjs — гасит баннер «You're out of Codex and Work usage»
// без перезапуска приложения.
//
// Механика:
//  * подключается к CDP рендерера (порт 9222, приложение должно быть запущено
//    с --remote-debugging-port=9222);
//  * каждые 20 секунд проверяет: в DOM виден баннер лимита, а данные
//    rate-limit-status (React Query) при этом здоровы — значит баннер
//    устаревший (ядро не знает, что роутер переключил аккаунт);
//  * в этом случае делает мягкую перезагрузку рендерера (location.reload) —
//    приложение не перезапускается, сессия сохраняется;
//  * если данные устарели — принудительно рефетчит запрос.
//
// Запускается сторожем (router-watchdog.ps1), который следит за его живучестью.

const CDP = 'http://127.0.0.1:9222';
const LOOP_MS = 20_000;
const RELOAD_COOLDOWN_MS = 180_000; // не чаще раза в 3 минуты
const STALE_DATA_MS = 600_000; // данные старше 10 минут => рефетч

function log(msg) {
  console.log(new Date().toISOString() + ' ' + msg);
}

async function findTarget() {
  const res = await fetch(CDP + '/json');
  const targets = await res.json();
  return (
    targets.find(
      (t) =>
        t.type === 'page' &&
        t.webSocketDebuggerUrl &&
        t.url.includes('index.html'),
    ) || null
  );
}

function cdpEvaluate(wsUrl, expression, timeoutMs = 8000) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    const timer = setTimeout(() => {
      try { ws.close(); } catch {}
      reject(new Error('cdp timeout'));
    }, timeoutMs);
    ws.addEventListener('open', () => {
      ws.send(
        JSON.stringify({
          id: 1,
          method: 'Runtime.evaluate',
          params: { expression, returnByValue: true, awaitPromise: true },
        }),
      );
    });
    ws.addEventListener('message', (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.id !== 1) return;
      clearTimeout(timer);
      try { ws.close(); } catch {}
      if (msg.result && msg.result.exceptionDetails) {
        reject(new Error('page exception: ' + JSON.stringify(msg.result.exceptionDetails.exception || msg.result.exceptionDetails)));
        return;
      }
      resolve(msg.result ? msg.result.result : msg);
    });
    ws.addEventListener('error', (e) => {
      clearTimeout(timer);
      reject(new Error('ws error: ' + (e.message || String(e))));
    });
  });
}

// Скрипт, выполняемый в странице: возвращает {stage, bannerVisible, healthy, dataAgeMs}.
const PROBE = `(() => {
  try {
    const root = document.querySelector('#root') || document.body;
    const ck = Object.keys(root).find((k) => k.startsWith('__reactContainer'));
    if (!ck) return { stage: 'no-react' };
    let rootFiber = root[ck];
    if (rootFiber && rootFiber.current) rootFiber = rootFiber.current;
    let qc = window.__bannerQc;
    if (!qc || typeof qc.getQueryCache !== 'function') {
      qc = null;
      const stack = [rootFiber];
      let hops = 0;
      while (stack.length && hops < 30000) {
        const f = stack.pop();
        if (!f) continue;
        hops++;
        const mp = f.memoizedProps;
        if (mp) {
          for (const key of ['client', 'value']) {
            const v = mp[key];
            if (v && typeof v.getQueryCache === 'function') { qc = v; break; }
          }
        }
        if (qc) break;
        if (f.child) stack.push(f.child);
        if (f.sibling) stack.push(f.sibling);
      }
      if (qc) window.__bannerQc = qc;
    }
    if (!qc) return { stage: 'no-query-client' };

    // Баннер в DOM: самый мелкий элемент с текстом «out of ... usage».
    let bannerVisible = false;
    const re = /out of[\\s\\S]{0,80}usage/i;
    let bestLen = Infinity;
    for (const el of document.querySelectorAll('div,aside,section,span,p')) {
      const t = el.innerText || '';
      if (!t || t.length > 600 || !re.test(t)) continue;
      if (el.offsetParent === null && getComputedStyle(el).position !== 'fixed') continue;
      if (t.length < bestLen) { bestLen = t.length; bannerVisible = true; }
    }

    // Данные лимита.
    const all = qc.getQueryCache().getAll();
    const q = all.find(
      (x) => Array.isArray(x.queryKey) && x.queryKey[0] === 'rate-limit-status' &&
        typeof x.queryKey[1] === 'string' && x.queryKey[1].startsWith('user-'),
    );
    let healthy = false, dataAgeMs = -1;
    if (q && q.state && q.state.data && q.state.data.rate_limit) {
      const rl = q.state.data.rate_limit;
      healthy = rl.allowed === true && rl.limit_reached === false;
      if (q.state.dataUpdatedAt) dataAgeMs = Date.now() - q.state.dataUpdatedAt;
    }
    return { stage: 'ok', bannerVisible, healthy, dataAgeMs };
  } catch (e) {
    return { stage: 'error', error: String(e && e.message || e) };
  }
})()`;

let lastReload = 0;
let lastRefetch = 0;

async function tick() {
  let target;
  try {
    target = await findTarget();
  } catch {
    return; // CDP недоступен — приложение без отладочного порта или закрыто.
  }
  if (!target) return;

  let probe;
  try {
    probe = await cdpEvaluate(target.webSocketDebuggerUrl, PROBE);
  } catch (e) {
    log('probe error: ' + e.message);
    return;
  }
  if (!probe || probe.value === undefined) return;
  const p = probe.value;
  if (p.stage !== 'ok') {
    // Страница ещё грузится — просто подождём следующего цикла.
    return;
  }

  const now = Date.now();

  // Устаревшие данные при видимом баннере — просим приложение перечитать лимит.
  if (p.bannerVisible && !p.healthy && p.dataAgeMs > STALE_DATA_MS && now - lastRefetch > 60_000) {
    lastRefetch = now;
    try {
      await cdpEvaluate(
        target.webSocketDebuggerUrl,
        `(window.__bannerQc && window.__bannerQc.refetchQueries({ queryKey: ['rate-limit-status'] }).then(() => 'refetched')) || 'no-qc'`,
      );
      log('stale banner + stale data -> refetchQueries');
    } catch (e) {
      log('refetch error: ' + e.message);
    }
    return;
  }

  // Баннер виден, а данные здоровы — баннер устаревший, мягко перезагружаем рендерер.
  if (p.bannerVisible && p.healthy && now - lastReload > RELOAD_COOLDOWN_MS) {
    lastReload = now;
    try {
      await cdpEvaluate(target.webSocketDebuggerUrl, `(() => { location.reload(); return 'reloading'; })()`);
      log('stale banner + healthy data -> renderer reload');
    } catch (e) {
      log('reload error: ' + e.message);
    }
  }
}

log('banner-watchdog started (port 9222, loop ' + LOOP_MS / 1000 + 's)');
while (true) {
  try {
    await tick();
  } catch (e) {
    log('tick error: ' + (e && e.message || String(e)));
  }
  await new Promise((r) => setTimeout(r, LOOP_MS));
}
