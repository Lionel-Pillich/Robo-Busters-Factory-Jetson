// Robo Busters: rechte Spalte mit allen Kameras (USB-Kameras der Station + RealSense RGB/Tiefe).
// Die RealSense kommt nicht ueber die Station, sondern ueber den eigenen Dienst, den das Gateway
// unter /realsense/ bereitstellt (siehe realsense/realsense_server.py).
import { memo, useEffect, useRef, useState } from 'react';
import type { FrameEntry } from '@/api/frame-parser';
import type { usbvideo } from '@/api/proto.js';
import CameraViewer from '@/usbvideo/CameraViewer';
import { getVideoSourceId, getVideoSourceLabel } from '@/usbvideo/camera-source';

// Feste Namen fuer bekannte Kameras (macOS unique id -> Name)
const CAMERA_NAMES: Record<string, string> = {
  '0x11400002c7f4a60': 'Greifer-Kamera',
  '0x11300002c7f4a60': 'Tisch-Kamera',
};

function cameraName(entry: FrameEntry<usbvideo.IRxEnvelope>): string {
  const uid = entry.data.camera?.uniqueId ?? '';
  return CAMERA_NAMES[uid] ?? getVideoSourceLabel(entry);
}

interface PolledImageProps {
  url: string;
  label: string;
  intervalMs?: number;
}

/** Laedt ein JPEG immer wieder neu (naechstes Bild erst, wenn das vorige da ist). */
const PolledImage = memo(function PolledImage({ url, label, intervalMs = 100 }: PolledImageProps) {
  const [src, setSrc] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const [fps, setFps] = useState(0);
  const frames = useRef(0);

  useEffect(() => {
    let stopped = false;
    let timer: number | undefined;
    let lastUrl: string | null = null;
    const fpsTimer = window.setInterval(() => {
      setFps(frames.current);
      frames.current = 0;
    }, 1000);

    const load = async () => {
      try {
        const res = await fetch(`${url}?t=${Date.now()}`, { cache: 'no-store', credentials: 'same-origin' });
        if (!res.ok) throw new Error(String(res.status));
        const blob = await res.blob();
        if (stopped) return;
        const next = URL.createObjectURL(blob);
        setSrc(next);
        if (lastUrl) URL.revokeObjectURL(lastUrl);
        lastUrl = next;
        frames.current += 1;
        setFailed(false);
        timer = window.setTimeout(load, intervalMs);
      } catch {
        if (stopped) return;
        setFailed(true);
        timer = window.setTimeout(load, 2000);
      }
    };
    void load();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
      window.clearInterval(fpsTimer);
      if (lastUrl) URL.revokeObjectURL(lastUrl);
    };
  }, [url, intervalMs]);

  return (
    <>
      {src && !failed ? (
        <img src={src} alt={label} className="h-full w-full object-contain" />
      ) : (
        <div className="flex h-full w-full items-center justify-center p-4 text-center text-xs text-text-muted">
          {failed ? 'RealSense-Dienst nicht erreichbar' : 'lädt …'}
        </div>
      )}
      {src && !failed && (
        <div className="absolute right-2 top-2 rounded bg-surface-secondary/80 px-2 py-1 font-mono text-xs text-text-primary">
          FPS: {fps}
        </div>
      )}
    </>
  );
});

function Tile({ label, fill, children }: { label: string; fill: boolean; children: React.ReactNode }) {
  return (
    <figure className={`relative m-0 w-full min-w-0 overflow-hidden rounded-lg border border-border-default bg-black ${
      fill ? 'h-full min-h-0' : 'aspect-[4/3]'
    }`}>
      {children}
      <figcaption className="absolute bottom-0 left-0 max-w-full rounded-tr-lg bg-surface-secondary/80 px-3 py-1.5 text-xs font-medium text-text-primary backdrop-blur-sm">
        <span className="block truncate">{label}</span>
      </figcaption>
    </figure>
  );
}

interface CameraColumnProps {
  videoSources: readonly FrameEntry<usbvideo.IRxEnvelope>[];
  /** true: Spalte hat feste Hoehe (Desktop) -> Kacheln teilen sie gleichmaessig auf */
  fill?: boolean;
}

const CameraColumn = memo(function CameraColumn({ videoSources, fill = false }: CameraColumnProps) {
  const sorted = [...videoSources].sort((a, b) => cameraName(a).localeCompare(cameraName(b), 'de'));
  const rows = Math.max(1, Math.ceil((sorted.length + 2) / 2));
  return (
    <aside
      aria-label="Kameras"
      className={`grid gap-3 ${fill ? 'h-full min-h-0 grid-cols-2' : 'grid-cols-1 sm:grid-cols-2'}`}
      style={fill ? { gridTemplateRows: `repeat(${rows}, minmax(0, 1fr))` } : undefined}
    >
      {sorted.map((entry) => (
        <Tile key={entry.queueId} label={cameraName(entry)} fill={fill}>
          <CameraViewer sourceId={getVideoSourceId(entry)} className="h-full w-full" />
        </Tile>
      ))}
      <Tile label="RealSense RGB" fill={fill}>
        <PolledImage url="/realsense/api/color.jpg" label="RealSense RGB" />
      </Tile>
      <Tile label="RealSense Tiefe (nah = rot, fern = blau)" fill={fill}>
        <PolledImage url="/realsense/api/depth.jpg" label="RealSense Tiefe" />
      </Tile>
    </aside>
  );
});

export default CameraColumn;
