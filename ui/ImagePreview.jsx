import React, { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChevronLeft, ChevronRight, Image as ImageIcon, Minus, Plus, X } from "lucide-react";

const ViewerContext = createContext(null);
const buttons = new WeakMap();
const projectImage = /^([A-Za-z]:[\\/]|file:\/\/\/)/i;
const remoteImage = /^https?:\/\//i;
const dataImage = /^data:image\/(?:png|jpeg|gif|webp|bmp|avif|x-icon|vnd.microsoft.icon|svg\+xml);base64,/i;
const extension = /\.(png|jpe?g|jfif|gif|webp|bmp|ico|avif|svg)$/i;
const mimeByExtension = { jpg: "jpeg", jfif: "jpeg", ico: "x-icon", svg: "svg+xml" };
export const imageFile = name => extension.test(name || "");
export function draftImage(file) {
  let type = file.mime;
  if (!/^image\/(png|jpeg|gif|webp|bmp|avif|x-icon|vnd\.microsoft\.icon|svg\+xml)$/i.test(type || "")) {
    const ext = extension.exec(file.name || "")?.[1].toLowerCase();
    if (!ext) return null;
    type = `image/${mimeByExtension[ext] || ext}`;
  }
  return file.data ? { src: `data:${type};base64,${file.data}`, name: file.name } : null;
}
export const storedImage = (chat, image) => ({ path: `chats/${chat}/images/${image.id}`, name: image.name });
export const outputImage = (chat, mid, file) => imageFile(file.name) ? {
  path: `chats/${chat}/messages/${mid}/outputs/${file.id}/image`, name: file.name,
} : null;
export function markdownImage(chat, src, name) {
  if (!src) return null;
  if (remoteImage.test(src) || dataImage.test(src)) return { src, name };
  if (!projectImage.test(src) && /^(?:[a-z][a-z0-9+.-]*:|\/\/)/i.test(src)) return null;
  return { path: `chats/${chat}/images/local?src=${encodeURIComponent(src)}`, name };
}

function useSource(item, visible = true) {
  const { fetchImage } = useContext(ViewerContext);
  const path = item?.path;
  const [loaded, setLoaded] = useState(null);
  useEffect(() => {
    if (!path || !visible) return;
    const controller = new AbortController();
    let loadedUrl;
    fetchImage(path, controller.signal).then(blob => {
      if (!controller.signal.aborted) {
        loadedUrl = URL.createObjectURL(blob);
        setLoaded({ path, url: loadedUrl });
      }
    }).catch(() => { if (!controller.signal.aborted) setLoaded({ path, error: true }); });
    return () => {
      controller.abort();
      if (loadedUrl) URL.revokeObjectURL(loadedUrl);
    };
  }, [fetchImage, path, visible]);
  return item?.src ? { url: item.src } : loaded?.path === path ? loaded || {} : {};
}

export function ImageThumb({ image, className = "", unavailable }) {
  const viewer = useContext(ViewerContext);
  const button = useRef(null);
  const [visible, setVisible] = useState(false);
  const [failed, setFailed] = useState(null);
  const { url, error } = useSource(image, visible);
  useEffect(() => {
    if (!button.current || !image?.path || visible) return;
    const observer = new IntersectionObserver(entries => {
      if (entries.some(e => e.isIntersecting)) { setVisible(true); observer.disconnect(); }
    });
    observer.observe(button.current);
    return () => observer.disconnect();
  }, [image?.path, visible]);
  if (!image) return null;
  if (unavailable && (error || (url && failed === url))) return unavailable;
  const name = image.name || "图片";
  return <button type="button" className={`imageThumb ${className}`} aria-label={`预览图片：${name}`} title={name}
    ref={node => { button.current = node; if (node) buttons.set(node, image); }} data-image-thumb
    onClick={e => {
      // A Markdown image may itself be linked. Preview it without also opening the link.
      e.preventDefault(); e.stopPropagation();
      const el = e.currentTarget;
      const group = [...(el.closest('[data-image-gallery]')?.querySelectorAll('[data-image-thumb]') || [el])];
      viewer.open(group.map(node => buttons.get(node)).filter(Boolean), Math.max(0, group.indexOf(el)), el);
    }}>
    {url && failed !== url ? <img src={url} alt={name} loading="lazy" referrerPolicy="no-referrer" onError={() => setFailed(url)}/> :
      <span className="imageFallback"><ImageIcon size={18}/>{error || failed === url && url ? "图片不可用" : name}</span>}
  </button>;
}

export function MessageImages({ chat, images }) {
  if (!images?.length) return null;
  return <div className="messageImages">{images.map((image, i) => <ImageThumb key={`${image.id}:${i}`} image={storedImage(chat, image)}/>)}</div>;
}

export function OutputPreview({ chat, mid, file }) {
  const image = outputImage(chat, mid, file);
  return image ? <ImageThumb image={image} className="outputPreview"/> : null;
}

function Lightbox({ gallery, index, select, close }) {
  const dialog = useRef(null);
  const item = gallery[index];
  const { url, error } = useSource(item);
  const [zoom, setZoom] = useState(1);
  const [nativeSize, setNativeSize] = useState(null);
  const [failed, setFailed] = useState(null);
  const stage = useRef(null);
  const zoomBy = amount => setZoom(n => Math.min(8, Math.max(.2, n * amount)));
  const step = direction => { select(n => (n + direction + gallery.length) % gallery.length); setZoom(1); setNativeSize(null); };
  useLayoutEffect(() => { dialog.current.showModal(); }, []);
  useLayoutEffect(() => { stage.current?.scrollTo({ top: 0, left: 0 }); }, [index]);
  return createPortal(<dialog className="imageViewer" aria-label="大图预览" ref={dialog}
    onCancel={e => { e.preventDefault(); close(); }}
    onClick={e => { if (e.target === e.currentTarget) close(); }}
    onKeyDown={e => {
      if (["ArrowLeft", "ArrowRight", "Escape", "+", "=", "-", "0"].includes(e.key)) {
        e.preventDefault(); e.stopPropagation();
        if (e.key === "Escape") close();
        else if (e.key === "ArrowLeft") step(-1);
        else if (e.key === "ArrowRight") step(1);
        else if (e.key === "0") setZoom(1);
        else zoomBy(e.key === "-" ? .8 : 1.25);
      }
    }}>
    <header><strong title={item.name}>{item.name || "图片"}</strong><small>{index + 1} / {gallery.length}</small>
      <button type="button" onClick={close} aria-label="关闭图片预览" autoFocus><X size={22}/></button></header>
    <div className="imageViewerStage" ref={stage}>
      {url && failed !== url ? <img key={url} src={url} alt={item.name || "图片"} referrerPolicy="no-referrer"
        style={nativeSize ? { width: `${nativeSize * zoom}px`, maxWidth: "none", maxHeight: "none" } : undefined}
        onLoad={e => {
          const el = e.currentTarget, area = stage.current;
          setNativeSize(Math.min(el.naturalWidth, Math.max(24, area.clientWidth - 24), Math.max(24, area.clientHeight - 24) * el.naturalWidth / el.naturalHeight));
        }} onError={() => setFailed(url)}/> : <span role="status">{error || failed === url && url ? "图片无法加载。" : "正在加载图片…"}</span>}
    </div>
    <footer>
      <button type="button" onClick={() => step(-1)} disabled={gallery.length < 2} aria-label="上一张"><ChevronLeft size={19}/></button>
      <button type="button" onClick={() => zoomBy(.8)} aria-label="缩小图片"><Minus size={18}/></button>
      <button type="button" onClick={() => setZoom(1)} aria-label="重置缩放" title="重置缩放">{Math.round(zoom * 100)}%</button>
      <button type="button" onClick={() => zoomBy(1.25)} aria-label="放大图片"><Plus size={18}/></button>
      <button type="button" onClick={() => step(1)} disabled={gallery.length < 2} aria-label="下一张"><ChevronRight size={19}/></button>
    </footer>
  </dialog>, document.body);
}

export function ImagePreviewProvider({ fetchImage, children }) {
  const [gallery, setGallery] = useState(null);
  const [index, select] = useState(0);
  const opener = useRef(null);
  const open = useCallback((group, at, element) => {
    if (!group.length) return;
    opener.current = element;
    select(at); setGallery(group);
  }, []);
  const close = () => { setGallery(null); requestAnimationFrame(() => opener.current?.focus({ preventScroll: true })); };
  return <ViewerContext.Provider value={{ open, fetchImage }}>{children}
    {gallery && <Lightbox gallery={gallery} index={index} select={select} close={close}/>}
  </ViewerContext.Provider>;
}
