import React, { createContext, memo, useContext, useState } from "react";
import { Check, Copy } from "lucide-react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import rehypeKatex from "rehype-katex";
import "katex/dist/katex.min.css";
import { remarkReplyMath } from "./mathCompatibility.ts";
import { parseRef, refUrlTransform, remarkInternalLinks, RefButton } from "../references.jsx";
import { ImageThumb, markdownImage } from "../ImagePreview.jsx";
import { FileAction, outputAt } from "./FileAction.jsx";

const ReplyLinks = createContext(null);
const EMPTY_OUTPUTS = [];

// In the side panel reuse only this chat's registered outputs, never a path from Markdown.
export function replyActions({ detail, titles, onOpenRef, onOutput, onOutputMenu }, message) {
  const chat = detail.id, workspace = detail.workspace?.path;
  const outputs = message ? message.meta?.outputs || EMPTY_OUTPUTS : detail.messages
    .filter(m => m.role === "assistant" && m.state === "done" && m.meta?.outputs?.length)
    .flatMap(m => m.meta.outputs.map(file => ({...file, mid: m.id}))).reverse();
  return {
    chat, workspace, outputs, compact: !message,
    findOutput: href => outputAt(outputs, href, workspace),
    refButton: (reference, label, key) => <RefButton key={key} reference={reference} title={titles.get(reference.cid)}
      open={() => onOpenRef(reference, message?.id)}>{label}</RefButton>,
    outputButton: (file, children) => <FileAction key={file.id} file={file}
      open={() => onOutput(chat, message?.id || file.mid, file, "open")}
      context={e => onOutputMenu(e, chat, message?.id || file.mid, file)}>{children}</FileAction>,
  };
}

const streamPlugins = [remarkGfm, remarkInternalLinks];
const settledPlugins = [remarkGfm, remarkReplyMath, remarkInternalLinks];
const mathRender = [[rehypeKatex, { trust: false, maxExpand: 500, maxSize: 32 }]];
// Keep Windows paths as text for our custom renderer. Only registered outputs
// get FileAction and only http(s) is ever used as an actual anchor href.
const windowsPath = /^(?:[a-z]:(?:[\\/]|%5c|%2f)|file:\/\/)/i;
function localPath(url) {
  if (!url || (!windowsPath.test(url) && /^(?:[a-z][a-z0-9+.-]*:|\/\/|#|\?)/i.test(url))) return "";
  const path = url.replace(/^file:\/\/\/(?=[a-z]:)/i, "").replace(/^file:\/\//i, "//");
  try { return decodeURIComponent(path); } catch { return path; }
}

function PathLabel({ path, children }) {
  const [status, setStatus] = useState("");
  async function copy(e) {
    e.preventDefault(); e.stopPropagation();
    try { await navigator.clipboard.writeText(path); setStatus("已复制"); }
    catch { setStatus("请选中路径复制"); }
  }
  return <span className="pathLabel">{children}{" "}<span className="pathText">{path}</span>
    <button type="button" onClick={copy} onBlur={() => setStatus("")} aria-label={`复制路径：${path}`} title={status || "复制路径"}>
      {status === "已复制" ? <Check size={13}/> : <Copy size={13}/>}
    </button>{status && status !== "已复制" && <span role="status">{status}</span>}
  </span>;
}

function ReplyLink({ href, children }) {
  const { findOutput, refButton, outputButton, compact } = useContext(ReplyLinks);
  const reference = parseRef(href);
  if (reference) return refButton(reference, children === href ? null : children);
  const output = findOutput(href);
  if (output) return outputButton(output, children);
  if (/^https?:\/\//i.test(href || "")) return <a href={href} target="_blank" rel="noreferrer noopener">{children}</a>;
  const path = localPath(href);
  if (path) return <PathLabel path={path}>{children !== path && children}</PathLabel>;
  return compact ? <span className="imagelabel">[链接不可用：{children}]</span> : <span>{children}</span>;
}
const mdComponents = {
  img: function ReplyImage({ src, alt }) {
    const { chat, compact } = useContext(ReplyLinks);
    const image = markdownImage(chat, src, alt || "图片");
    const label = <span className="imagelabel">[图片：{alt || "不可用"}]</span>;
    const path = localPath(src);
    const fallback = path ? <PathLabel path={path}>[图片不可用：{alt || "图片"}]</PathLabel> : compact && label;
    return image ? <ImageThumb image={image} className="markdownImage" unavailable={fallback}/> : fallback || label;
  },
  a: ReplyLink,
  pre: ({ children }) => <pre tabIndex={0} aria-label="代码块">{children}</pre>,
  table: ({ children }) => <div className="mdTableScroll" tabIndex={0} role="region" aria-label="表格横向滚动"><table>{children}</table></div>,
};
// Like DSH, defer TeX layout until the reply settles. Link actions read current
// context separately so unrelated updates don't reparse settled replies.
const Body = memo(function Body({ text, streaming, outputs, workspace }) {
  return <Markdown remarkPlugins={streaming ? streamPlugins : settledPlugins}
    rehypePlugins={streaming ? undefined : mathRender} skipHtml
    urlTransform={(url, key) => key === "src" || key === "href" && (windowsPath.test(url) || outputAt(outputs, url, workspace)) ? url : refUrlTransform(url, key)}
    components={mdComponents}>{text}</Markdown>;
});

export function ReplyMarkdown({ text, streaming = false, links }) {
  return <ReplyLinks.Provider value={links}>
    <div className={links.compact ? "md cxMarkdown" : "md"}>
      <Body text={text} streaming={streaming} outputs={links.outputs} workspace={links.workspace}/>
    </div>
  </ReplyLinks.Provider>;
}
