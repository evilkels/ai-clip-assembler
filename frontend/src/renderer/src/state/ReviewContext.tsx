import {
  createContext,
  useCallback,
  // Codebase-wide convention is useContext; prefer-use migration is tracked by
  // the react-doctor-triage plan, not done piecemeal here.
  // react-doctor-disable-next-line react-doctor/no-react19-deprecated-apis
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import {
  addRecentProject,
  applyTimelineOp,
  activateProject,
  createProject,
  createProjectFromFolder,
  findMoreClips as requestFindMore,
  getClipsWithFallback,
  getLastOpenedRecentProject,
  getTimelineDocument,
  listRecentProjects,
  redoTimeline,
  resumeAiScoring as requestAiScoringResume,
  relocateRecentProject,
  renameRecentProject as renameRecentProjectEntry,
  removeRecentProject,
  regenerateDraft as requestDraft,
  rederiveClips as requestClipRederive,
  rescanProject,
  subscribeTimelineEvents,
  TimelineRevisionConflictError,
  undoTimeline,
  updateCloudAiConsent,
  updateSelectedHarness,
  type FindMoreMode,
  type TimelineDocument,
  type TimelineItem,
  type TimelineSnapshot,
} from '../api/client';
import type {
  AnalysisStatus,
  AnalysisResult,
  AssemblyProfile,
  AssemblyRecommendation,
  ClipCandidate,
  ClipDecision,
  ClipGenerationPreferenceUpdate,
  ClipGenerationStats,
  FormatName,
  HarnessUsageMetadata,
  RecentProject,
  Trim,
  UploadedVideo,
} from '../types/clip';

interface ReviewState {
  projectId: string | null;
  projectName: string | null;
  projectFolder: string | null;
  cloudAiConsent: boolean;
  selectedHarness: string;
  effectiveHarness: string | null;
  setSelectedHarness: (harness: string) => void;
  recentProjects: RecentProject[];
  uploadedVideos: UploadedVideo[];
  analysisStatus: AnalysisStatus;
  loading: boolean;
  error: string | null;
  clips: ClipCandidate[];
  decisions: Record<string, ClipDecision>;
  acceptedOrder: string[];
  trims: Record<string, Trim>;
  /** Authoritative timeline items from the backend Timeline Document. */
  timelineItems: TimelineItem[];
  /** One atomic authoritative document + identity snapshot. */
  timelineSnapshot: TimelineSnapshot | null;
  profile: AssemblyProfile;
  setProfile: (profile: AssemblyProfile) => void;
  targetDuration: number;
  setTargetDuration: (seconds: number) => void;
  include: (clipId: string) => void;
  exclude: (clipId: string) => void;
  resetDecision: (clipId: string) => void;
  moveAccepted: (clipId: string, direction: -1 | 1) => void;
  reorderAccepted: (clipId: string, toIndex: number) => void;
  sortAcceptedChronologically: () => void;
  setTrim: (clipId: string, trim: Trim) => void;
  /** Drive any operation through the backend operations core (used by the editor). */
  applyTimelineOperation: (
    operation: string,
    args: Record<string, unknown>,
    expectedRevision?: number,
  ) => Promise<void>;
  /** Mirror an authoritative snapshot, e.g. the `current_snapshot` of a revision conflict. */
  reconcileTimelineSnapshot: (snapshot: TimelineSnapshot) => void;
  /** With `expectedRevision`, undoes only if no newer edit landed; a conflict reconciles and rethrows. */
  undo: (expectedRevision?: number) => Promise<void>;
  redo: () => Promise<void>;
  setProjectId: (id: string | null) => void;
  setUploadedVideos: (videos: UploadedVideo[]) => void;
  setAnalysisStatus: (status: AnalysisStatus) => void;
  setCloudAiConsent: (consented: boolean) => Promise<void>;
  applyAnalysisResult: (result: AnalysisResult) => void;
  resumeAiScoring: () => Promise<void>;
  resumingAiScoring: boolean;
  resumeError: string | null;
  recommendation: AssemblyRecommendation | null;
  generationStats: ClipGenerationStats | null;
  harnessMetadata: HarnessUsageMetadata | null;
  draftFormat: FormatName | null;
  regenerateDraft: (
    params: { format: FormatName } | { profile: AssemblyProfile; targetDurationSec: number },
  ) => Promise<void>;
  rederiveClips: (preferences: ClipGenerationPreferenceUpdate) => Promise<void>;
  /** Appends Candidate Clips for one Source Video; resolves to how many were added. */
  findMoreClips: (fileId: string, mode: FindMoreMode) => Promise<number>;
  findMorePendingFileIds: ReadonlySet<string>;
  /** Candidate Clips added by the latest successful Find more. */
  newClipIds: ReadonlySet<string>;
  createUploadProject: () => Promise<void>;
  openProjectFolder: (folderPath: string) => Promise<void>;
  refreshRecentProjects: () => Promise<void>;
  removeRecent: (folderPath: string) => Promise<void>;
  renameRecent: (folderPath: string, name: string) => Promise<void>;
  relocateRecent: (folderPath: string) => Promise<void>;
  rescanOpenProject: () => Promise<void>;
  acceptedCount: number;
  totalCount: number;
}

const Ctx = createContext<ReviewState | null>(null);

// Serializes MCP project activations: rapid project switches must not
// interleave and leave the backend runtime descriptor on a stale project.
let activationChain: Promise<void> = Promise.resolve();

// Provider size and useState-vs-useReducer shape are deliberate-defer items
// owned by the react-doctor-triage plan (Batch 2/3), not reworked under 009.
// react-doctor-disable-next-line react-doctor/no-giant-component, react-doctor/prefer-useReducer
export function ReviewProvider({ children }: { children: ReactNode }) {
  const [projectId, setProjectId] = useState<string | null>(null);
  const [projectName, setProjectName] = useState<string | null>(null);
  const [projectFolder, setProjectFolder] = useState<string | null>(null);
  const [cloudAiConsent, setCloudAiConsentState] = useState(false);
  const [selectedHarness, setSelectedHarnessState] = useState('manual');
  const [effectiveHarness, setEffectiveHarnessState] = useState<string | null>(null);
  const [recentProjects, setRecentProjects] = useState<RecentProject[]>([]);
  const [uploadedVideos, setUploadedVideos] = useState<UploadedVideo[]>([]);
  const [analysisStatus, setAnalysisStatus] = useState<AnalysisStatus>({ phase: 'idle' });
  const [clips, setClipCandidates] = useState<ClipCandidate[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [decisions, setDecisions] = useState<Record<string, ClipDecision>>({});
  const [acceptedOrder, setAcceptedOrder] = useState<string[]>([]);
  const [trims, setTrims] = useState<Record<string, Trim>>({});
  const [timelineItems, setTimelineItems] = useState<TimelineItem[]>([]);
  const [timelineSnapshot, setTimelineSnapshot] = useState<TimelineSnapshot | null>(null);
  const [profile, setProfile] = useState<AssemblyProfile>('cinematic_highlight');
  const [targetDuration, setTargetDuration] = useState(120);
  const [recommendation, setRecommendation] = useState<AssemblyRecommendation | null>(null);
  const [generationStats, setGenerationStats] = useState<ClipGenerationStats | null>(null);
  const [harnessMetadata, setHarnessMetadata] = useState<HarnessUsageMetadata | null>(null);
  const [resumingProjectIds, setResumingProjectIds] = useState<Set<string>>(() => new Set());
  const [resumeError, setResumeError] = useState<string | null>(null);
  const [draftFormat, setDraftFormat] = useState<FormatName | null>(null);
  // One `projectId/fileId` entry per running Find more request.
  const [findMorePending, setFindMorePending] = useState<ReadonlySet<string>>(() => new Set());
  const [newClipIds, setNewClipIds] = useState<ReadonlySet<string>>(() => new Set());

  // The latest authoritative document, kept in a ref so operation handlers can
  // map a Candidate Clip to its Timeline Item without re-rendering churn.
  const documentRef = useRef<TimelineDocument | null>(null);
  const didAutoOpenProject = useRef(false);
  const openStartedRef = useRef(false);
  // The project currently open, so an in-flight response for a previous one is not applied.
  const activeProjectRef = useRef(projectId);
  // A throwaway empty Map per render is cheaper than a lazy-init branch.
  // react-doctor-disable-next-line react-doctor/rerender-lazy-ref-init
  const resumePromisesRef = useRef<Map<string, Promise<void>>>(new Map());
  useLayoutEffect(() => {
    activeProjectRef.current = projectId;
  }, [projectId]);

  // Reconcile local review state from the authoritative Timeline Document. The
  // backend document is the source of truth; the GUI mirrors it.
  const reconcileFromDocument = useCallback((document: TimelineDocument) => {
    documentRef.current = document;
    setTimelineItems(document.items);
    const order: string[] = [];
    const seenSourceIds = new Set<string>();
    const itemTrims: Record<string, Trim> = {};
    for (const item of document.items) {
      if (!seenSourceIds.has(item.source_clip_id)) {
        seenSourceIds.add(item.source_clip_id);
        order.push(item.source_clip_id);
      }
      if (!(item.source_clip_id in itemTrims)) {
        itemTrims[item.source_clip_id] = { start_sec: item.start_sec, end_sec: item.end_sec };
      }
    }
    setAcceptedOrder(order);
    setTrims((current) => ({ ...current, ...itemTrims }));
    setDecisions(document.decisions as Record<string, ClipDecision>);
    if (document.profile) setProfile(document.profile);
    if (document.target_duration_sec !== null) setTargetDuration(document.target_duration_sec);
  }, []);

  const reconcileTimelineSnapshot = useCallback(
    (snapshot: TimelineSnapshot) => {
      setTimelineSnapshot(snapshot);
      reconcileFromDocument(snapshot.document);
    },
    [reconcileFromDocument],
  );

  const itemIdForClip = useCallback((clipId: string): string | undefined => {
    return documentRef.current?.items.find((item) => item.source_clip_id === clipId)?.item_id;
  }, []);

  // Single mutation path: every GUI edit runs through the backend operations
  // core and reconciles from the returned document (the SSE stream reconciles
  // the same way for edits made by agents).
  const applyTimelineOperation = useCallback(
    async (
      operation: string,
      args: Record<string, unknown>,
      expectedRevision?: number,
    ): Promise<void> => {
      if (!projectId) return;
      const requested = projectId;
      try {
        const snapshot = await applyTimelineOp(requested, operation, args, expectedRevision);
        if (activeProjectRef.current === requested) {
          reconcileTimelineSnapshot(snapshot);
          setError(null);
        }
        return;
      } catch (reason: unknown) {
        const stillActive = activeProjectRef.current === requested;
        if (reason instanceof TimelineRevisionConflictError) {
          if (stillActive) reconcileTimelineSnapshot(reason.detail.current_snapshot);
        }
        if (expectedRevision !== undefined) throw reason;
        if (stillActive) {
          setError(reason instanceof Error ? reason.message : 'Timeline operation failed');
          getTimelineDocument(requested)
            .then((snapshot) => {
              if (activeProjectRef.current === requested) reconcileTimelineSnapshot(snapshot);
            })
            .catch(() => {});
        }
        return;
      }
    },
    [projectId, reconcileTimelineSnapshot],
  );

  const refreshTimelineDocument = useCallback(async () => {
    if (!projectId) return;
    try {
      reconcileTimelineSnapshot(await getTimelineDocument(projectId));
    } catch {
      /* transient; SSE or the next op will reconcile */
    }
  }, [projectId, reconcileTimelineSnapshot]);

  // Hydration: load candidates + the authoritative document for the project.
  // The setState calls below run in one async resolution to seed independent
  // hydration state, not a render-time cascade.
  // react-doctor-disable-next-line react-doctor/no-cascading-set-state
  useEffect(() => {
    if (!projectId) return;
    let alive = true;
    setLoading(true);
    Promise.all([getClipsWithFallback(projectId), getTimelineDocument(projectId).catch(() => null)])
      .then(([loaded, document]) => {
        if (!alive) return;
        setClipCandidates(loaded);
        setError(null);
        setTrims(
          Object.fromEntries(
            loaded.map((clip) => [clip.clip_id, { start_sec: clip.start_sec, end_sec: clip.end_sec }]),
          ),
        );
        if (document) reconcileTimelineSnapshot(document);
      })
      .catch((reason: unknown) => {
        if (alive) setError(reason instanceof Error ? reason.message : 'Unable to load clip candidates');
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [projectId, reconcileTimelineSnapshot]);

  useEffect(() => {
    if (!projectId) return;
    activationChain = activationChain
      .then(() => activateProject(projectId))
      .catch((err) => {
        console.warn('Failed to activate project for MCP clients', err);
      });
  }, [projectId]);

  // Live-sync: an agent's edit (in-app or external over MCP) emits
  // `timeline-changed`; reconcile from the authoritative document so it appears
  // live in the GUI.
  useEffect(() => {
    if (!projectId) return;
    const unsubscribe = subscribeTimelineEvents(projectId, () => {
      void refreshTimelineDocument();
    });
    return unsubscribe;
  }, [projectId, refreshTimelineDocument]);

  const resetProjectSession = useCallback(() => {
    setClipCandidates([]);
    setDecisions({});
    setAcceptedOrder([]);
    setTrims({});
    setTimelineItems([]);
    setTimelineSnapshot(null);
    documentRef.current = null;
    setAnalysisStatus({ phase: 'idle' });
    setError(null);
    setRecommendation(null);
    setGenerationStats(null);
    setHarnessMetadata(null);
    setEffectiveHarnessState(null);
    setProfile('cinematic_highlight');
    setTargetDuration(120);
    setDraftFormat(null);
    setNewClipIds(new Set());
  }, []);

  const refreshRecentProjects = useCallback(async () => {
    setRecentProjects(await listRecentProjects());
  }, []);

  useEffect(() => {
    // Load-on-mount fetch of recent projects, not state derived from props.
    // react-doctor-disable-next-line react-doctor/no-derived-state
    refreshRecentProjects().catch(() => {});
  }, [refreshRecentProjects]);

  const createUploadProject = useCallback(async () => {
    openStartedRef.current = true;
    setLoading(true);
    try {
      const { project_id } = await createProject();
      setProjectId(project_id);
      setProjectName('Upload Project');
      setProjectFolder(null);
      setCloudAiConsentState(false);
      setSelectedHarnessState('manual');
      setUploadedVideos([]);
      resetProjectSession();
    } finally {
      setLoading(false);
    }
  }, [resetProjectSession]);

  const openProjectFolder = useCallback(
    async (folderPath: string) => {
      // Any open (manual or auto) cancels the pending startup auto-open so a
      // slow-resolving auto-open can't clobber a project the user just chose.
      openStartedRef.current = true;
      setLoading(true);
      try {
        const result = await createProjectFromFolder(folderPath);
        setProjectId(result.project_id);
        setProjectName(result.project.name);
        setProjectFolder(result.project_folder);
        setCloudAiConsentState(result.project.cloud_ai_consent);
        setUploadedVideos(result.videos);
        resetProjectSession();
        setSelectedHarnessState(result.selected_harness ?? result.project.harness ?? 'manual');
        setEffectiveHarnessState(result.effective_harness ?? null);
        setGenerationStats(result.generation_stats ?? null);
        setHarnessMetadata(result.metadata ?? null);
        setRecentProjects(await addRecentProject(result.project_folder, result.project.name));
      } finally {
        setLoading(false);
      }
    },
    [resetProjectSession],
  );

  useEffect(() => {
    if (didAutoOpenProject.current) return;
    didAutoOpenProject.current = true;

    getLastOpenedRecentProject()
      .then((project) =>
        project && !openStartedRef.current ? openProjectFolder(project.folderPath) : undefined,
      )
      .catch(() => {});
  }, [openProjectFolder]);

  const removeRecent = useCallback(async (folderPath: string) => {
    setRecentProjects(await removeRecentProject(folderPath));
  }, []);

  const renameRecent = useCallback(async (folderPath: string, name: string) => {
    setRecentProjects(await renameRecentProjectEntry(folderPath, name));
  }, []);

  const relocateRecent = useCallback(async (folderPath: string) => {
    setRecentProjects(await relocateRecentProject(folderPath));
  }, []);

  const rescanOpenProject = useCallback(async () => {
    if (!projectId || !projectFolder) return;
    setLoading(true);
    try {
      const result = await rescanProject(projectId);
      setProjectName(result.project.name);
      setProjectFolder(result.project_folder);
      setCloudAiConsentState(result.project.cloud_ai_consent);
      setUploadedVideos(result.videos);
      resetProjectSession();
      setSelectedHarnessState(result.selected_harness ?? result.project.harness ?? 'manual');
      setEffectiveHarnessState(result.effective_harness ?? null);
      setRecentProjects(await addRecentProject(result.project_folder, result.project.name));
    } finally {
      setLoading(false);
    }
  }, [projectId, projectFolder, resetProjectSession]);

  const setClips = useCallback((nextClips: ClipCandidate[]) => {
    setClipCandidates(nextClips);
    setTrims(
      Object.fromEntries(
        nextClips.map((clip) => [clip.clip_id, { start_sec: clip.start_sec, end_sec: clip.end_sec }]),
      ),
    );
    setDecisions({});
    setAcceptedOrder([]);
    setTimelineItems([]);
    setNewClipIds(new Set());
  }, []);

  // Unlike setClips, keeps decisions, order, trims and Timeline Items.
  const applyClipLibrary = useCallback(
    (nextClips: ClipCandidate[], nextStats: ClipGenerationStats | null) => {
      setClipCandidates(nextClips);
      setGenerationStats(nextStats);
    },
    [],
  );

  const applyAnalysisResult = useCallback(
    (result: AnalysisResult) => {
      // Analysis rebuilt the backend draft; seed the pool, then reconcile from
      // the freshly built Timeline Document.
      setClips(result.clips);
      setRecommendation(result.recommendation);
      setGenerationStats(result.generation_stats ?? null);
      setHarnessMetadata(result.metadata ?? null);
      if (result.selected_harness) setSelectedHarnessState(result.selected_harness);
      setEffectiveHarnessState(result.effective_harness ?? null);
      setProfile(result.recommendation.profile);
      setTargetDuration(result.recommendation.target_duration_sec);
      setDraftFormat(result.recommendation.format ?? null);
      void refreshTimelineDocument();
    },
    [refreshTimelineDocument, setClips],
  );

  const resumeAiScoring = useCallback(() => {
    if (!projectId) return Promise.resolve();
    const requestedProjectId = projectId;
    const activeRequest = resumePromisesRef.current.get(requestedProjectId);
    if (activeRequest) return activeRequest;
    setResumeError(null);
    setResumingProjectIds((current) => new Set(current).add(requestedProjectId));
    const request = (async () => {
      try {
        const result = await requestAiScoringResume(requestedProjectId);
        if (activeProjectRef.current === requestedProjectId) applyAnalysisResult(result);
      } catch (reason: unknown) {
        if (activeProjectRef.current === requestedProjectId) {
          setResumeError(reason instanceof Error ? reason.message : 'Unable to finish AI scoring');
        }
      } finally {
        resumePromisesRef.current.delete(requestedProjectId);
        setResumingProjectIds((current) => {
          const next = new Set(current);
          next.delete(requestedProjectId);
          return next;
        });
      }
    })();
    resumePromisesRef.current.set(requestedProjectId, request);
    return request;
  }, [applyAnalysisResult, projectId]);

  const regenerateDraft = useCallback(
    async (
      params: { format: FormatName } | { profile: AssemblyProfile; targetDurationSec: number },
    ) => {
      if (!projectId) return;
      const result = await requestDraft(projectId, params);
      if ('format' in params) {
        setDraftFormat(params.format);
        setProfile(result.profile);
      } else {
        setProfile(params.profile);
        setTargetDuration(params.targetDurationSec);
        setDraftFormat(null);
      }
      await refreshTimelineDocument();
    },
    [projectId, refreshTimelineDocument],
  );

  const rederiveClips = useCallback(
    async (preferences: ClipGenerationPreferenceUpdate) => {
      if (!projectId) return;
      setLoading(true);
      setError(null);
      try {
        const result = await requestClipRederive(projectId, preferences);
        applyAnalysisResult(result);
      } catch (reason: unknown) {
        const message = reason instanceof Error ? reason.message : 'Unable to regenerate clips';
        setError(message);
        throw reason;
      } finally {
        setLoading(false);
      }
    },
    [applyAnalysisResult, projectId],
  );

  const findMoreClips = useCallback(
    async (fileId: string, mode: FindMoreMode): Promise<number> => {
      if (!projectId) return 0;
      const requested = projectId;
      const key = `${requested}/${fileId}`;
      setFindMorePending((current) => new Set(current).add(key));
      try {
        const result = await requestFindMore(requested, fileId, mode);
        if (activeProjectRef.current === requested) {
          applyClipLibrary(result.clips, result.generation_stats ?? null);
          setNewClipIds(new Set(result.added_clip_ids));
          // The candidate list is part of the Review context fingerprint.
          await refreshTimelineDocument();
        }
        return result.added_count;
      } finally {
        setFindMorePending((current) => {
          const next = new Set(current);
          next.delete(key);
          return next;
        });
      }
    },
    [applyClipLibrary, projectId, refreshTimelineDocument],
  );

  const findMorePendingFileIds = useMemo(() => {
    const prefix = `${projectId}/`;
    const fileIds = new Set<string>();
    for (const key of findMorePending) {
      if (key.startsWith(prefix)) fileIds.add(key.slice(prefix.length));
    }
    return fileIds;
  }, [findMorePending, projectId]);

  const include = useCallback(
    (clipId: string) => {
      void applyTimelineOperation('include', { clip_id: clipId });
    },
    [applyTimelineOperation],
  );

  const exclude = useCallback(
    (clipId: string) => {
      void applyTimelineOperation('exclude', { clip_id: clipId });
    },
    [applyTimelineOperation],
  );

  const resetDecision = useCallback(
    (clipId: string) => {
      void applyTimelineOperation('reset_decision', { clip_id: clipId });
    },
    [applyTimelineOperation],
  );

  const reorderAccepted = useCallback(
    (clipId: string, toIndex: number) => {
      const itemId = itemIdForClip(clipId);
      if (itemId) void applyTimelineOperation('reorder', { item_id: itemId, to_index: toIndex });
    },
    [applyTimelineOperation, itemIdForClip],
  );

  const moveAccepted = useCallback(
    (clipId: string, direction: -1 | 1) => {
      const index = acceptedOrder.indexOf(clipId);
      if (index < 0) return;
      const target = index + direction;
      if (target < 0 || target >= acceptedOrder.length) return;
      reorderAccepted(clipId, target);
    },
    [acceptedOrder, reorderAccepted],
  );

  const sortAcceptedChronologically = useCallback(() => {
    const byId = new Map(clips.map((clip) => [clip.clip_id, clip]));
    const captureKey = (id: string): string => {
      const clip = byId.get(id);
      return clip?.source_created_at ?? clip?.file_name ?? '';
    };
    // ES2022 target: toSorted() unavailable; spread keeps acceptedOrder immutable.
    // react-doctor-disable-next-line react-doctor/js-tosorted-immutable
    const sorted = [...acceptedOrder].sort((a, b) => {
      const ka = captureKey(a);
      const kb = captureKey(b);
      if (ka !== kb) return ka < kb ? -1 : 1;
      return (byId.get(a)?.start_sec ?? 0) - (byId.get(b)?.start_sec ?? 0);
    });
    void (async () => {
      for (let index = 0; index < sorted.length; index += 1) {
        const itemId = itemIdForClip(sorted[index]);
        // Reorder ops are revision-guarded; each must commit before the next or
        // the backend rejects a stale expected_revision. Sequential by design.
        // react-doctor-disable-next-line react-doctor/async-await-in-loop
        if (itemId) await applyTimelineOperation('reorder', { item_id: itemId, to_index: index });
      }
    })();
  }, [acceptedOrder, applyTimelineOperation, clips, itemIdForClip]);

  const setTrim = useCallback(
    (clipId: string, trim: Trim) => {
      const itemId = itemIdForClip(clipId);
      if (itemId) {
        void applyTimelineOperation('set_bounds', {
          item_id: itemId,
          start_sec: trim.start_sec,
          end_sec: trim.end_sec,
        });
      } else {
        setTrims((prev) => ({ ...prev, [clipId]: trim }));
      }
    },
    [applyTimelineOperation, itemIdForClip],
  );

  const selectProfile = useCallback(
    (nextProfile: AssemblyProfile) => {
      void applyTimelineOperation('set_profile', { profile: nextProfile });
    },
    [applyTimelineOperation],
  );

  const selectTargetDuration = useCallback(
    (seconds: number) => {
      void applyTimelineOperation('set_target_duration', { target_duration_sec: seconds });
    },
    [applyTimelineOperation],
  );

  const undo = useCallback(
    async (expectedRevision?: number) => {
      if (!projectId) return;
      const requested = projectId;
      try {
        const snapshot = await undoTimeline(requested, expectedRevision);
        if (activeProjectRef.current === requested) {
          reconcileTimelineSnapshot(snapshot);
          setError(null);
        }
      } catch (reason: unknown) {
        if (activeProjectRef.current === requested) {
          if (reason instanceof TimelineRevisionConflictError) {
            reconcileTimelineSnapshot(reason.detail.current_snapshot);
          }
          if (expectedRevision === undefined) {
            setError(reason instanceof Error ? reason.message : 'Unable to undo Timeline edit');
          }
        }
        if (expectedRevision !== undefined) throw reason;
      }
    },
    [projectId, reconcileTimelineSnapshot],
  );

  const redo = useCallback(async () => {
    if (!projectId) return;
    const requested = projectId;
    try {
      const snapshot = await redoTimeline(requested);
      if (activeProjectRef.current === requested) {
        reconcileTimelineSnapshot(snapshot);
        setError(null);
      }
    } catch (reason: unknown) {
      if (activeProjectRef.current === requested) {
        setError(reason instanceof Error ? reason.message : 'Unable to redo Timeline edit');
      }
    }
  }, [projectId, reconcileTimelineSnapshot]);

  const setCloudAiConsent = useCallback(
    async (consented: boolean) => {
      if (!projectId) return;
      const result = await updateCloudAiConsent(projectId, consented);
      setCloudAiConsentState(result.cloud_ai_consent);
    },
    [projectId],
  );

  const selectHarness = useCallback(
    (harness: string) => {
      if (harness === selectedHarness) return;
      setSelectedHarnessState(harness);
      if (!projectId) return;
      void updateSelectedHarness(projectId, harness).catch((reason: unknown) => {
        setError(reason instanceof Error ? reason.message : 'Unable to save Selected Harness');
      });
    },
    [projectId, selectedHarness],
  );

  const value = useMemo<ReviewState>(
    () => ({
      projectId,
      projectName,
      projectFolder,
      cloudAiConsent,
      selectedHarness,
      effectiveHarness,
      setSelectedHarness: selectHarness,
      recentProjects,
      uploadedVideos,
      analysisStatus,
      loading,
      error,
      clips,
      decisions,
      acceptedOrder,
      trims,
      timelineItems,
      timelineSnapshot,
      profile,
      setProfile: selectProfile,
      targetDuration,
      setTargetDuration: selectTargetDuration,
      include,
      exclude,
      resetDecision,
      moveAccepted,
      reorderAccepted,
      sortAcceptedChronologically,
      setTrim,
      applyTimelineOperation,
      reconcileTimelineSnapshot,
      undo,
      redo,
      setProjectId,
      setUploadedVideos,
      setAnalysisStatus,
      setCloudAiConsent,
      applyAnalysisResult,
      resumeAiScoring,
      resumingAiScoring: Boolean(projectId && resumingProjectIds.has(projectId)),
      resumeError,
      recommendation,
      generationStats,
      harnessMetadata,
      draftFormat,
      regenerateDraft,
      rederiveClips,
      findMoreClips,
      findMorePendingFileIds,
      newClipIds,
      createUploadProject,
      openProjectFolder,
      refreshRecentProjects,
      removeRecent,
      renameRecent,
      relocateRecent,
      rescanOpenProject,
      acceptedCount: acceptedOrder.length,
      totalCount: clips.length,
    }),
    [
      projectId,
      projectName,
      projectFolder,
      cloudAiConsent,
      selectedHarness,
      effectiveHarness,
      recentProjects,
      uploadedVideos,
      analysisStatus,
      loading,
      error,
      clips,
      decisions,
      acceptedOrder,
      trims,
      timelineItems,
      timelineSnapshot,
      profile,
      targetDuration,
      generationStats,
      harnessMetadata,
      resumingProjectIds,
      resumeError,
      selectProfile,
      selectTargetDuration,
      include,
      exclude,
      resetDecision,
      moveAccepted,
      reorderAccepted,
      sortAcceptedChronologically,
      setTrim,
      applyTimelineOperation,
      reconcileTimelineSnapshot,
      undo,
      redo,
      setCloudAiConsent,
      selectHarness,
      applyAnalysisResult,
      resumeAiScoring,
      recommendation,
      draftFormat,
      regenerateDraft,
      rederiveClips,
      findMoreClips,
      findMorePendingFileIds,
      newClipIds,
      createUploadProject,
      openProjectFolder,
      refreshRecentProjects,
      removeRecent,
      renameRecent,
      relocateRecent,
      rescanOpenProject,
    ],
  );

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useReview(): ReviewState {
  const ctx = useContext(Ctx);
  if (!ctx) throw new Error('useReview must be used within ReviewProvider');
  return ctx;
}
