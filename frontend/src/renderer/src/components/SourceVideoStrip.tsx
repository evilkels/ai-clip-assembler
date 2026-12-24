import { useRef, useState, type FocusEvent, type KeyboardEvent } from 'react';
import type { FindMoreMode } from '../api/client';
import type { ClipCandidate, UploadedVideo } from '../types/clip';
import { useReview } from '../state/ReviewContext';

const CHOICES: Array<{ mode: FindMoreMode; label: string }> = [
  { mode: 'more', label: 'More clips' },
  { mode: 'longer', label: 'Longer clips' },
];

function clipCountLabel(count: number): string {
  if (count === 0) return 'No clips yet';
  return `${count} clip${count === 1 ? '' : 's'}`;
}

function resultMessage(mode: FindMoreMode, added: number, fileName: string): string {
  if (added === 0) {
    return mode === 'longer'
      ? `No longer steady stretches in ${fileName} — try More clips`
      : `No more clips found in ${fileName}`;
  }
  const noun = `${mode === 'longer' ? 'longer ' : ''}clip${added === 1 ? '' : 's'}`;
  return `Added ${added} ${noun} from ${fileName}`;
}

// Module-level so React calls it only when the menu item mounts.
const focusOnMount = (element: HTMLButtonElement | null) => element?.focus();

interface SourceVideoRowProps {
  video: UploadedVideo;
  clipCount: number;
  analyzed: boolean;
  pending: boolean;
  onChoose: (mode: FindMoreMode) => void;
}

function SourceVideoRow({ video, clipCount, analyzed, pending, onChoose }: SourceVideoRowProps) {
  const [open, setOpen] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  const findRef = useRef<HTMLDivElement>(null);

  // Focus leaving the button and menu is an outside click or a Tab away.
  const closeWhenFocusLeaves = (event: FocusEvent) => {
    if (!findRef.current?.contains(event.relatedTarget)) setOpen(false);
  };

  const closeToButton = () => {
    setOpen(false);
    buttonRef.current?.focus();
  };

  const onKeyDown = (event: KeyboardEvent) => {
    if (!open) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      closeToButton();
      return;
    }
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    event.preventDefault();
    const items = Array.from(menuRef.current?.querySelectorAll('button') ?? []);
    const step = event.key === 'ArrowDown' ? 1 : -1;
    const current = items.indexOf(document.activeElement as HTMLButtonElement);
    items[(current + step + items.length) % items.length]?.focus();
  };

  return (
    <li className="source-video-row">
      <span className="source-video-name" title={video.file_name}>{video.file_name}</span>
      <span className="source-video-count">{clipCountLabel(clipCount)}</span>
      <div ref={findRef} className="source-video-find">
        <button
          ref={buttonRef}
          type="button"
          className="btn subtle"
          aria-haspopup="menu"
          aria-expanded={open}
          onKeyDown={onKeyDown}
          onBlur={closeWhenFocusLeaves}
          // aria-disabled while pending, so the button keeps keyboard focus.
          aria-disabled={pending || undefined}
          disabled={!analyzed}
          title={analyzed ? undefined : 'Analyze this video on the Import step first'}
          onClick={() => {
            if (!pending) setOpen((current) => !current);
          }}
        >
          {pending ? 'Finding…' : 'Find more'}
        </button>
        {open ? (
          <div
            ref={menuRef}
            className="source-video-menu"
            role="menu"
            tabIndex={-1}
            aria-label={`Find more in ${video.file_name}`}
            onMouseDown={(event) => event.preventDefault()}
            onKeyDown={onKeyDown}
            onBlur={closeWhenFocusLeaves}
          >
            {CHOICES.map(({ mode, label }, index) => (
              <button
                key={mode}
                ref={index === 0 ? focusOnMount : undefined}
                type="button"
                role="menuitem"
                onClick={() => {
                  closeToButton();
                  onChoose(mode);
                }}
              >
                {label}
              </button>
            ))}
          </div>
        ) : null}
      </div>
    </li>
  );
}

/** One row per Source Video, including those without Candidate Clips. */
export function SourceVideoStrip({ clipsByFile }: { clipsByFile: Map<string, ClipCandidate[]> }) {
  const { uploadedVideos, generationStats, findMoreClips, findMorePendingFileIds } = useReview();
  const [status, setStatus] = useState('');

  if (uploadedVideos.length === 0) return null;

  const find = async (video: UploadedVideo, mode: FindMoreMode) => {
    try {
      const added = await findMoreClips(video.file_id, mode);
      setStatus(resultMessage(mode, added, video.file_name));
    } catch (reason: unknown) {
      setStatus(reason instanceof Error ? reason.message : 'Unable to find more clips');
    }
  };

  return (
    <div className="source-video-strip" data-testid="source-video-strip">
      <h3>Source videos</h3>
      <ul>
        {uploadedVideos.map((video) => (
          <SourceVideoRow
            key={video.file_id}
            video={video}
            clipCount={clipsByFile.get(video.file_id)?.length ?? 0}
            // Every analyzed Source Video has generation stats.
            analyzed={Boolean(generationStats?.per_file[video.file_id])}
            pending={findMorePendingFileIds.has(video.file_id)}
            onChoose={(mode) => void find(video, mode)}
          />
        ))}
      </ul>
      <p className="source-video-status" role="status" aria-live="polite">{status}</p>
    </div>
  );
}
