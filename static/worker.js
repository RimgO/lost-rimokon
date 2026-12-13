/* 公開デモ版 (GitHub Pages など、Pythonサーバーが無い場所) 用。
   server.py と ir_protocols.py を Pyodide でブラウザ内に読み込み、/api/* と同じ処理をここで行う。
   赤外線は送信できないので、信号の生成と表示・書き出しだけになる。 */
"use strict";
importScripts("https://cdn.jsdelivr.net/pyodide/v0.29.5/full/pyodide.js");

// Python側の _fetch の代わり (Worker内なので同期XHRが使える)
self.fetchSync = url => {
  const x = new XMLHttpRequest();
  x.open("GET", url, false);
  x.overrideMimeType("text/plain; charset=utf-8");
  x.send();
  if (x.status !== 200) throw new Error("HTTP " + x.status + " " + url);
  return x.responseText;
};

const ready = (async () => {
  const py = await loadPyodide();
  for (const f of ["ir_protocols.py", "server.py"]) {
    const r = await fetch(f);
    if (!r.ok) throw new Error(f + " を読み込めませんでした");
    py.FS.writeFile("/home/pyodide/" + f, await r.text());
  }
  py.runPython(`
import js, server
server.BROWSER = True
server._fetch = lambda url: str(js.fetchSync(url))
`);
  return py.globals.get("server").browser_call;
})();

self.onmessage = async e => {
  const {id, url, body} = e.data;
  try {
    const call = await ready;
    self.postMessage({id, ...JSON.parse(call(url, body === null ? undefined : JSON.stringify(body)))});
  } catch (err) {
    self.postMessage({id, status: 500, obj: {error: "ブラウザ内の処理に失敗しました: " + err.message}, headers: {}});
  }
};
