import { useEffect, useState } from 'react';
import type { RefObject } from 'react';

/**
 * Robo Busters: Hoehe, die ein Element von seiner Oberkante bis zum Fensterrand fuellen kann.
 * Liefert null unterhalb von `minWidthPx` (dort wird gestapelt und gescrollt).
 */
export function useViewportFill(
  ref: RefObject<HTMLElement | null>,
  minWidthPx: number,
  enabled = true,
  bottomGapPx = 16,
): number | null {
  const [height, setHeight] = useState<number | null>(null);

  useEffect(() => {
    let frame = 0;
    const measure = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const el = ref.current;
        if (!enabled || !el || window.innerWidth < minWidthPx) {
          setHeight(null);
          return;
        }
        const top = el.getBoundingClientRect().top + window.scrollY;
        // Untergrenze: auf sehr flachen Fenstern lieber scrollen als alles zu quetschen
        setHeight(Math.max(420, Math.floor(window.innerHeight - top - bottomGapPx)));
      });
    };
    measure();
    window.addEventListener('resize', measure);
    // Kopfzeile kann umbrechen (Statusleiste) -> Position aendert sich ohne Fenster-Resize
    const observer = new ResizeObserver(measure);
    if (ref.current?.parentElement) observer.observe(ref.current.parentElement);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener('resize', measure);
      observer.disconnect();
    };
  }, [ref, minWidthPx, enabled, bottomGapPx]);

  return height;
}
