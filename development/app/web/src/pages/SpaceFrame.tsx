import { useLayoutEffect, useRef, useState } from 'react';
import { Err } from '../components/ui';
import { api, errText, type Json } from '../lib/api';

type State = { data: Json; data_version: number };
type Saved = State & { space_id: string; version: number };
export type Frame = Saved & { revision: number; files: Record<string, string>; writable: boolean };

// 仅此固定文档进 srcdoc。文件和数据经独立端口握手传入，模板只在不透明源内解析。
const BOOT = String.raw`<!doctype html>
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'">
<meta charset="utf-8">
<body>正在打开作品…
<script>
(() => {
function start(event) {
  if (event.source !== parent || event.ports.length !== 1) return;
  window.removeEventListener('message', start);
  const { session, space_id, version, readonly, files, data, data_version } = event.data;
  const port = event.ports[0];
  const pending = new Map();
  let seq = 0, state = { data, data_version };
  const read = () => structuredClone(state);
  port.onmessage = ({ data: reply }) => {
    if (reply.session !== session || reply.space_id !== space_id || reply.version !== version) return;
    const job = pending.get(reply.request);
    if (!job) return;
    pending.delete(reply.request);
    if (reply.error) return job.reject(new Error(reply.error));
    state = { data: reply.data, data_version: reply.data_version };
    job.resolve(read());
  };
  function save(data, expected_data_version) {
    return new Promise((resolve, reject) => {
      if (readonly) throw new Error('当前版本只读。');
      const request = ++seq;
      port.postMessage({ action: 'save', session, space_id, version, request, expected_data_version, data });
      pending.set(request, { resolve, reject });
    });
  }
  Object.defineProperty(window, 'zbird', { value: Object.freeze({
    read, save, readonly, files: Object.freeze(files)
  }) });
  function fail() {
    const note = document.createElement('p');
    note.setAttribute('role', 'alert');
    note.textContent = '作品运行失败，请检查项目脚本和相对路径。';
    document.body.prepend(note);
  }
  window.addEventListener('error', fail, { once: true });
  window.addEventListener('unhandledrejection', fail, { once: true });
  function source(name) {
    const path = name.replace(/^(?:\.\/)+/, '');
    if (!Object.hasOwn(files, path)) throw new Error('缺少作品文件');
    return files[path];
  }
  try {
    const page = new DOMParser().parseFromString(source('index.html'), 'text/html');
    for (const item of page.querySelectorAll('base,meta[http-equiv],iframe,object,embed')) item.remove();
    for (const link of page.querySelectorAll('link')) {
      if (!link.relList.contains('stylesheet')) { link.remove(); continue; }
      const style = document.createElement('style');
      style.textContent = source(link.getAttribute('href'));
      link.replaceWith(style);
    }
    const scripts = Array.from(page.querySelectorAll('script'));
    document.head.append(...page.head.childNodes);
    document.body.replaceWith(page.body);
    for (const item of scripts) {
      if (item.type && !/^(text|application)\/javascript$/i.test(item.type)) continue;
      const script = document.createElement('script');
      script.textContent = item.hasAttribute('src') ? source(item.getAttribute('src')) : item.textContent;
      item.replaceWith(script);
    }
    document.dispatchEvent(new Event('DOMContentLoaded', { bubbles: true }));
    window.dispatchEvent(new Event('load'));
  } catch { fail(); }
}
window.addEventListener('message', start);
})();
</script>`;

// MessagePort 传递结构化克隆，不限于 JSON；不能默默丢弃字段或把非法数字改成 null。
function jsonObject(data: unknown): data is Json {
  if (!data || typeof data !== 'object' || Array.isArray(data)) return false;
  const seen = new Set<object>();
  function valid(value: unknown): boolean {
    if (value === null || typeof value === 'string' || typeof value === 'boolean') return true;
    if (typeof value !== 'object') return Number.isFinite(value);
    if (seen.has(value)) return false;
    seen.add(value);
    if (Array.isArray(value)) return Object.keys(value).length === value.length && value.every(valid);
    return Object.getPrototypeOf(value) === Object.prototype && Object.values(value).every(valid);
  }
  try { return valid(data); } catch { return false; }
}

function attach(host: HTMLDivElement, frame: Frame, readonly: boolean, report: (message: string) => void) {
  const iframe = document.createElement('iframe');
  iframe.title = readonly ? '作品只读预览' : '已发布的作品';
  iframe.setAttribute('sandbox', 'allow-scripts');
  iframe.referrerPolicy = 'no-referrer';
  iframe.srcdoc = BOOT;
  const { space_id, version, revision } = frame;
  const session = crypto.getRandomValues(new Uint32Array(4)).join('-');
  let dataVersion = frame.data_version;
  let port: MessagePort | undefined;
  let closed = false;
  let saving = false;
  function close() {
    closed = true;
    if (port) { port.onmessage = null; port.close(); }
    iframe.onload = null;
    iframe.remove();
  }
  iframe.onload = () => {
    if (closed) return;
    if (port || !iframe.contentWindow) {
      close();
      report('作品已离开原页面，请关闭后重新打开。');
      return;
    }
    const { port1, port2 } = new MessageChannel();
    port = port1;
    port1.onmessage = async ({ data: m }) => {
      if (closed || m?.action !== 'save' || m.session !== session || m.space_id !== space_id ||
          m.version !== version || !Number.isSafeInteger(m.request) || m.request < 1) return;
      const address = { session, space_id, version, request: m.request };
      const reject = (error: string) => {
        report(error);
        port1.postMessage({ ...address, error });
      };
      if (readonly) return reject('此版本只读。');
      if (saving) return reject('上一次保存尚未完成。');
      if (!jsonObject(m.data)) return reject('只能保存 JSON 对象。');
      if (m.expected_data_version !== dataVersion) return reject('数据版本不符，请重新打开作品。');
      saving = true;
      try {
        const saved = await api.post<Saved>('/spaces/' + encodeURIComponent(space_id) + '/state', {
          version, expected_revision: revision, expected_data_version: dataVersion, data: m.data,
        });
        if (closed) return;
        if (saved.space_id !== space_id || saved.version !== version || !jsonObject(saved.data) ||
            !Number.isSafeInteger(saved.data_version) || ![dataVersion, dataVersion + 1].includes(saved.data_version))
          throw Error('保存回执与作品或版本不符。');
        dataVersion = saved.data_version;
        report('');
        port1.postMessage({ ...address, data: saved.data, data_version: dataVersion });
      } catch (e) {
        if (closed) return;
        reject(errText(e) + ' 请重新打开作品核对。');
      } finally { saving = false; }
    };
    // 不透明源没有可用的 targetOrigin。只向这个窗口送出一次专用端口，不监听宿主 window。
    iframe.contentWindow.postMessage({
      session, space_id, version, readonly, files: frame.files, data: frame.data, data_version: dataVersion,
    }, '*', [port2]);
  };
  host.append(iframe);
  return close;
}

export default function SpaceFrame({ frame, preview }: { frame: Frame; preview: boolean }) {
  const host = useRef<HTMLDivElement>(null);
  const [error, setError] = useState('');
  const readonly = preview || frame.writable !== true;
  // Activity 隐藏只会断开 effect。直接移除独立子文档，不能仅用 display:none 隐藏脚本。
  useLayoutEffect(() => {
    if (host.current) return attach(host.current, frame, readonly, setError);
  }, [frame, readonly]);
  return <>
    {error && <Err msg={error} />}
    <div className="space-stage" ref={host} />
  </>;
}
