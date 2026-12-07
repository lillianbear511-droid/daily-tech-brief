/* Service worker.
   - Shell (html/css/js/data): network-first, so a new build shows up on the
     first open.
   - Media (audio/icons): **not touched at all while online**. The handler does
     not call respondWith, so the browser issues its own native media request
     and the service worker is nowhere in the path. A previous version
     forwarded media with fetch(request) and re-emitted the server's Response;
     that still stalls or cuts playback on iOS Safari, because the media loader
     rejects responses that arrive through a worker at all — not just the ones
     we build by hand.
   - The cache exists only for OFFLINE playback. The page asks the worker to
     fill it in the background (see the message handler), never on the
     playback path. */
const V = 'dtb-v16';
const SHELL = [
  './', './index.html', './styles.css', './app.js', './assess.js', './coach.js', './manifest.json',
  './icons/icon-180.png', './icons/icon-192.png', './icons/icon-512.png',
];

self.addEventListener('install', e => {
  // addAll rejects the whole install if one file 404s, which leaves the old
  // worker running forever. Each URL fails on its own instead.
  e.waitUntil(
    caches.open(V)
      .then(c => Promise.all(SHELL.map(u => c.add(u).catch(() => {}))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== V).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

const isMedia = p => /\/audio\//.test(p) || /\/icons\//.test(p);

/* "bytes=0-1023" | "bytes=1024-" | "bytes=-500" */
function parseRange(header, size) {
  const m = /^bytes=(\d*)-(\d*)$/.exec((header || '').trim());
  if (!m) return null;
  const [, a, b] = m;
  if (a === '' && b === '') return null;
  let start, end;
  if (a === '') {
    const n = parseInt(b, 10);
    if (!n) return null;
    start = Math.max(0, size - n);
    end = size - 1;
  } else {
    start = parseInt(a, 10);
    end = b === '' ? size - 1 : Math.min(parseInt(b, 10), size - 1);
  }
  if (!Number.isFinite(start) || !Number.isFinite(end)) return null;
  if (start > end || start >= size) return null;
  return { start, end };
}

async function slice(res, rangeHeader) {
  const buf = await res.arrayBuffer();
  const size = buf.byteLength;
  const r = parseRange(rangeHeader, size);
  if (!r) {
    return new Response(null, {
      status: 416,
      headers: {
        'Content-Range': `bytes */${size}`,
        'Content-Length': '0',
        'Accept-Ranges': 'bytes',
        'Content-Type': 'audio/mpeg',
      },
    });
  }
  const body = buf.slice(r.start, r.end + 1);
  return new Response(body, {
    status: 206,
    statusText: 'Partial Content',
    headers: {
      // Pages answers with audio/mp3; Safari's media loader is happier with
      // the canonical type when the response comes from a service worker.
      'Content-Type': 'audio/mpeg',
      'Content-Length': String(body.byteLength),
      'Content-Range': `bytes ${r.start}-${r.end}/${size}`,
      'Accept-Ranges': 'bytes',
    },
  });
}

/* Only trust entries we wrote ourselves, with the exact byte count recorded.
   A cache row left half-written (an abandoned prefetch) is worse than no
   cache at all: slicing it produces a Content-Range whose total is the short
   length, and the player stops after those few seconds. */
function complete(res) {
  const n = Number(res.headers.get('X-DTB-Size'));
  const len = Number(res.headers.get('Content-Length'));
  return n > 0 && (!len || n === len);
}

/* Buffer the entire body BEFORE writing, off the playback path. Writing a
   live stream means a client that drops the response can leave a truncated
   row behind; a byte array is atomic and always complete. */
async function remember(fresh, key, cache) {
  try {
    const buf = await fresh.arrayBuffer();
    const headers = new Headers(fresh.headers);
    // The bytes are decoded already; keeping an encoding header would make
    // the next reader try to decode them a second time.
    headers.delete('Content-Encoding');
    headers.delete('Transfer-Encoding');
    headers.set('Content-Length', String(buf.byteLength));
    headers.set('X-DTB-Size', String(buf.byteLength));
    await cache.put(key, new Response(buf, { status: 200, headers }));
  } catch { /* quota or aborted body */ }
}

async function media(request, cache) {
  const key = new Request(request.url);
  const range = request.headers.get('range');
  const idle = Promise.resolve();

  // ONLINE, ranged or not: return the server's own response. Never consult
  // the cache here — even a complete cached 200 is a Response we built by
  // hand, and Safari has mishandled exactly that. 206 is the normal ranged
  // answer; some servers ignore Range and return the whole 200, also fine.
  const fresh = await fetch(request).catch(() => null);
  if (fresh && (fresh.status === 200 || fresh.status === 206)) {
    const background = (!range && fresh.status === 200)
      ? remember(fresh.clone(), key, cache)
      : idle;
    return { resp: fresh, background };
  }

  // Network down, or the file vanished (404/5xx). Only now is a cached copy
  // safe to serve. ignoreVary because Pages sends Vary: Accept-Encoding.
  const hit = await cache.match(key, { ignoreVary: true });
  if (hit && hit.status === 200 && complete(hit)) {
    return { resp: range ? await slice(hit, range) : hit, background: idle };
  }
  return { resp: Response.error(), background: idle };
}

self.addEventListener('fetch', e => {
  const { request } = e;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== location.origin) return;

  if (isMedia(url.pathname)) {
    // Online: no respondWith, no cache lookup, no Response object built here.
    // The browser talks to the server directly and the worker is invisible.
    if (navigator.onLine !== false) return;
    const task = caches.open(V).then(c => media(request, c));
    e.respondWith(task.then(x => x.resp));
    // Keep the worker alive until the offline copy is fully written.
    e.waitUntil(task.then(x => x.background).catch(() => {}));
    return;
  }

  e.respondWith((async () => {
    const cache = await caches.open(V);
    try {
      const fresh = await fetch(request);
      if (fresh && fresh.ok) cache.put(request, fresh.clone());
      return fresh;
    } catch {
      const hit = await cache.match(request, { ignoreSearch: true });
      if (hit) return hit;
      if (request.mode === 'navigate') return (await cache.match('./index.html')) || Response.error();
      return Response.error();
    }
  })());
});

/* Offline copies are downloaded HERE, off the playback path, so a live <audio>
   request never has to wait on (or share a connection with) a prefetch. The
   page just names the files; the worker owns the cache namespace, so the
   version in `V` can never drift between the two. */
async function prefetch(urls) {
  const cache = await caches.open(V);
  for (const u of urls) {
    const key = new Request(new URL(u, self.location).href);
    if (await cache.match(key, { ignoreVary: true }).catch(() => null)) continue;
    try {
      const r = await fetch(key, { cache: 'no-store' });
      if (r.ok && r.status === 200) await remember(r, key, cache);
    } catch { /* offline, quota, or aborted */ }
  }
}

self.addEventListener('message', e => {
  const d = e.data || {};
  if (d.type === 'prefetch-media' && Array.isArray(d.urls)) {
    e.waitUntil(prefetch(d.urls));
  }
});
