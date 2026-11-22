import { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import {
  Bot,
  Send,
  Paperclip,
  X,
  Trash2,
  AlertCircle,
  CheckCircle2,
  Search,
  BarChart3,
  Wallet,
  Image,
  CalendarDays,
  Clock,
  Download,
} from 'lucide-react';
import { api } from '../lib/api';
import { queryClient } from '../lib/queryClient';
import { useAuth } from '../lib/auth';
import { ImageViewer } from '../components/ui/ImageViewer';
import { cn, toLocalDate } from '../lib/utils';
import { useVisualViewport } from '../lib/hooks';
import { useT } from '../lib/i18n';
import type { TfKey, TfTranslator } from '../lib/i18n';

// ─── Types ───────────────────────────────────────────────────────────

interface Message {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  timestamp: number;
  /** Data URL from FileReader for rendering in the bubble */
  imageUrl?: string;
  /** Server-side path returned from upload, sent with chat request */
  image_path?: string;
  intent?: string;
  confidence?: number;
  ledger_id?: number;
  /** ephemeral clarify options for the LAST assistant message — not persisted */
  options?: ClarifyOption[];
  /** persisted chat_message row id (once known) — enables deleting
      just-sent messages without a history reload */
  serverId?: number;
}

interface ChatResponse {
  reply: string;
  intent?: string;
  confidence?: number;
  ledger_id?: number;
  needs_ledger?: boolean;
  /** HITL clarify quick options (top-N by habit) — buttons are additive */
  options?: ClarifyOption[];
  user_msg_id?: number;
  assistant_msg_id?: number;
}

/** One HITL clarify quick option; click sends `value` as a normal message. */
interface ClarifyOption {
  label: string;
  value: string;
}

interface UploadResponse {
  path: string;
  filename: string;
  url: string;
}

/** Item shape of GET /api/v1/agent/history (ascending, oldest → newest) */
interface ChatHistoryItem {
  id: number;
  role: 'user' | 'assistant';
  content: string;
  intent: string | null;
  image_url: string | null;
  created_at: string;
}

/** Item shape of GET /api/v1/agent/history/dates — one session per local day. */
interface ChatSession {
  date: string; // local YYYY-MM-DD
  count: number;
}

/** Item shape of GET /api/v1/agent/suggestions — label renders, text sends. */
interface ChatSuggestion {
  label: string;
  text: string;
}

/** One insertable token of an input-assist chip. */
interface SuggestionCompletion {
  label: string;
  insert: string;
  kind: 'category' | 'amount';
}

/** Item shape of GET /api/v1/agent/suggestions/entities — matched locally. */
interface SuggestionEntity {
  trigger: string;
  kind: 'account' | 'title';
  completions: SuggestionCompletion[];
}

/** Minutes to add to local time to get UTC (JS getTimezoneOffset convention). */
const TZ_OFFSET = new Date().getTimezoneOffset();

// Documents — PDF statements and CSV/Excel ledger/bill exports — upload
// as-is and send file_path; images send image_path. Browsers often leave a
// CSV's MIME empty, so the extension is the primary signal.
const DOC_EXT_RE = /\.(pdf|csv|xlsx|xls)$/i;
const DOC_MIME_TYPES = [
  'application/pdf',
  'text/csv',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  'application/vnd.ms-excel',
];
const isDocFile = (f: File | null | undefined): boolean =>
  !!f && (DOC_EXT_RE.test(f.name) || DOC_MIME_TYPES.includes(f.type));

/** Local calendar date key 'YYYY-MM-DD' of a Date. */
function localDateKey(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

/** 'YYYY-MM-DD' → local Date at midnight (for weekday/label rendering). */
function dateKeyToDate(key: string): Date {
  return new Date(`${key}T00:00:00`);
}

/** Compact session label: '2/6', with year prefix when not current year. */
function fmtSessionLabel(key: string): string {
  const d = dateKeyToDate(key);
  const now = new Date();
  const prefix = d.getFullYear() !== now.getFullYear() ? `${d.getFullYear()}/` : '';
  return `${prefix}${d.getMonth() + 1}/${d.getDate()}`;
}

// ─── Helpers ─────────────────────────────────────────────────────────

function relativeTime(tr: TfTranslator, ts: number): string {
  const diff = Date.now() - ts;
  const sec = Math.floor(diff / 1000);
  if (sec < 10) return tr('chat.justNow');
  if (sec < 60) return tr('chat.secAgo', { n: sec });
  const min = Math.floor(sec / 60);
  if (min < 60) return tr('chat.minAgo', { n: min });
  const hr = Math.floor(min / 60);
  if (hr < 24) return tr('chat.hrAgo', { n: hr });
  const day = Math.floor(hr / 24);
  if (day < 30) return tr('chat.dayAgo', { n: day });
  return new Date(ts).toLocaleDateString();
}

function absoluteTime(ts: number): string {
  return new Date(ts).toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function generateId(): string {
  if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID();
  return `${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

// ─── Constants ───────────────────────────────────────────────────────

const SUGGESTIONS: { key: TfKey; icon: React.ElementType }[] = [
  { key: 'chat.sug1', icon: Wallet },
  { key: 'chat.sug2', icon: BarChart3 },
  { key: 'chat.sug3', icon: Search },
  { key: 'chat.sug4', icon: Image },
  { key: 'chat.sug5', icon: Wallet },
];

/** Icons cycled over personalized suggestion chips. */
const CHIP_ICONS = [Wallet, BarChart3, Search, Image];

/* Kept-alive pages never remount, so their queries refresh only through
 * invalidation — these bases cover everything the agent can write. */
const AGENT_DATA_QUERY_KEYS = [
  'txs',
  'recent-txs',
  'balances',
  'accounts',
  'account',
  'categories',
  'ledgers',
  'budgets',
  'scheduled',
  'report-monthly',
  'report-balances',
  'summary',
];

const INTENT_BADGES: Record<
  string,
  { labelKey: TfKey; color: string; icon: React.ElementType }
> = {
  record: {
    labelKey: 'chat.intent.recorded',
    color: 'text-emerald-400 border-emerald-500/30',
    icon: CheckCircle2,
  },
  query: {
    labelKey: 'chat.intent.query',
    color: 'text-blue-400 border-blue-500/30',
    icon: Search,
  },
  report: {
    labelKey: 'chat.intent.report',
    color: 'text-amber-400 border-amber-500/30',
    icon: BarChart3,
  },
  clarify: {
    labelKey: 'chat.intent.clarify',
    color: 'text-purple-400 border-purple-500/30',
    icon: AlertCircle,
  },
};

// ─── Component ───────────────────────────────────────────────────────

export function Chat() {
  // State
  const { user, updateUser } = useAuth();
  const userId = user?.id ?? 0;
  const { keyboardOpen } = useVisualViewport();
  const tr = useT();
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [imagePreview, setImagePreview] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const [showClearConfirm, setShowClearConfirm] = useState(false);
  // full-size image viewer (click a thumbnail to open, click anywhere to close)
  const [viewingImage, setViewingImage] = useState<string | null>(null);

  // delete a single chat message (server row + local bubble); plain async —
  // this dialog's flow manages state manually
  const [deletingMsg, setDeletingMsg] = useState(false);
  const delMsg = {
    isPending: deletingMsg,
    mutate: async (msg: Message) => {
      setDeletingMsg(true);
      try {
        await api.del(`/agent/messages/${msg.serverId}?user_id=${userId}`);
        setMessages((m) => m.filter((x) => x.id !== msg.id));
      } catch (e) {
        console.warn('Failed to delete message:', e);
      } finally {
        setDeletingMsg(false);
      }
    },
  };

  // ── Day sessions (one per local calendar day) ──────────────────
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [datesLoading, setDatesLoading] = useState(true);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [activeDate, setActiveDate] = useState<string>(() => localDateKey(new Date()));
  // personalized quick-entry chips from own txn history; empty until loaded
  const [suggestions, setSuggestions] = useState<ChatSuggestion[]>([]);
  // input-assist trigger entities (matched locally while typing)
  const [entities, setEntities] = useState<SuggestionEntity[]>([]);
  // time-of-day habit hints (passive, dismissable, fill-only)
  const [hints, setHints] = useState<ChatSuggestion[]>([]);
  const [hintsDismissed, setHintsDismissed] = useState(false);
  const activeDateRef = useRef(activeDate);

  // Refs
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const messagesContainerRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const isUserScrolledUp = useRef(false);

  // ─── Auto-scroll ───────────────────────────────────────────────

  const scrollToBottom = useCallback((smooth = true) => {
    messagesEndRef.current?.scrollIntoView({
      behavior: smooth ? 'smooth' : 'auto',
      block: 'end',
    });
  }, []);

  const handleScroll = useCallback(() => {
    const el = messagesContainerRef.current;
    if (!el) return;
    const threshold = 80;
    isUserScrolledUp.current =
      el.scrollHeight - el.scrollTop - el.clientHeight > threshold;
  }, []);

  useEffect(() => {
    if (!isUserScrolledUp.current) {
      // Use requestAnimationFrame so DOM has settled after state update
      requestAnimationFrame(() => scrollToBottom(true));
    }
  }, [messages, loading, scrollToBottom]);

  // Scroll on first load / empty state
  useEffect(() => {
    scrollToBottom(false);
  }, [scrollToBottom]);

  // ─── Load chat history (best-effort, once on mount) ────────────

  // ─── Day sessions (one per local calendar day) ─────────────

  const refreshDates = useCallback(async () => {
    try {
      const dates = await api.get<ChatSession[]>(
        `/agent/history/dates?user_id=${userId}&tz_offset=${TZ_OFFSET}`,
      );
      setSessions(dates);
    } catch (e) {
      console.warn('Failed to load chat sessions:', e);
    } finally {
      setDatesLoading(false);
    }
  }, [userId]);

  const loadDay = useCallback(
    async (date: string): Promise<Message[]> => {
      setHistoryLoading(true);
      try {
        const history = await api.get<ChatHistoryItem[]>(
          `/agent/history?user_id=${userId}&date=${date}&tz_offset=${TZ_OFFSET}`,
        );
        // Backend timestamps are naive-UTC; toLocalDate appends Z so they
        // parse as UTC instead of being mistaken for local time (-8h off).
        return history.map((h) => ({
          id: String(h.id),
          role: h.role,
          content: h.content,
          timestamp: toLocalDate(h.created_at)?.getTime() ?? 0,
          intent: h.intent ?? undefined,
          imageUrl: h.image_url ?? undefined,
          serverId: h.id,
        }));
      } catch (e) {
        console.warn('Failed to load chat history:', e);
        return [];
      } finally {
        setHistoryLoading(false);
      }
    },
    [userId],
  );

  useEffect(() => {
    let cancelled = false;

    refreshDates();

    // Personalized chips — best-effort; the static fallback stays on failure
    api
      .get<ChatSuggestion[]>(`/agent/suggestions?tz_offset=${TZ_OFFSET}`)
      .then((rows) => {
        if (!cancelled) setSuggestions(rows);
      })
      .catch((e) => console.warn('Failed to load suggestions:', e));

    // Input-assist entities + time hints — same best-effort contract
    api
      .get<SuggestionEntity[]>(`/agent/suggestions/entities?tz_offset=${TZ_OFFSET}`)
      .then((rows) => {
        if (!cancelled) setEntities(rows);
      })
      .catch((e) => console.warn('Failed to load suggestion entities:', e));
    api
      .get<ChatSuggestion[]>(`/agent/suggestions/hints?tz_offset=${TZ_OFFSET}`)
      .then((rows) => {
        if (!cancelled) setHints(rows);
      })
      .catch((e) => console.warn('Failed to load time hints:', e));

    (async () => {
      const today = localDateKey(new Date());
      const loaded = await loadDay(today);
      if (cancelled) return;
      // Seed initial state only — never clobber messages already sent.
      setMessages((existing) => (existing.length > 0 ? existing : loaded));
    })();

    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function selectDate(date: string) {
    if (date === activeDate || historyLoading) return;
    setActiveDate(date);
    activeDateRef.current = date;
    const loaded = await loadDay(date);
    // A send (or another click) may have switched the day meanwhile.
    if (activeDateRef.current === date) setMessages(loaded);
  }

  // ─── File handling ─────────────────────────────────────────────

  const handleFileSelect = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;

    const isDoc = isDocFile(file);
    const isImage = ['image/jpeg', 'image/png', 'image/webp'].includes(file.type);
    if (!isDoc && !isImage) {
      alert(tr('chat.badFileType'));
      return;
    }

    // Validate size (images 10 MB, documents 20 MB)
    const maxBytes = (isDoc ? 20 : 10) * 1024 * 1024;
    if (file.size > maxBytes) {
      alert(isDoc ? tr('chat.fileTooLarge') : tr('chat.imageTooLarge'));
      return;
    }

    setSelectedFile(file);
    if (isDoc) {
      setImagePreview(null);   // no local preview — composer renders a chip
    } else {
      const reader = new FileReader();
      reader.onload = (ev) => setImagePreview(ev.target?.result as string);
      reader.readAsDataURL(file);
    }

    // Reset input so the same file can be reselected
    e.target.value = '';
  };

  const clearSelectedFile = useCallback(() => {
    setSelectedFile(null);
    setImagePreview(null);
  }, []);

  const handleAttachClick = () => {
    fileInputRef.current?.click();
  };

  // ─── Send message ──────────────────────────────────────────────

  async function send(forcedText?: string) {
    const text = (forcedText ?? input).trim();
    const hasFile = selectedFile !== null;

    if (!text && !hasFile) return;
    if (loading || uploading) return;

    // Chat sessions are per local calendar day — a send always targets
    // today's session; jump back if the user is browsing an older one.
    const today = localDateKey(new Date());
    const stillToday = () => activeDateRef.current === today;
    if (activeDateRef.current !== today) {
      setActiveDate(today);
      activeDateRef.current = today;
      setMessages(await loadDay(today));
    }

    // Capture image data URL before clearing state
    const captureImageUrl = imagePreview;
    const sendingDoc = isDocFile(selectedFile);

    // Optimistically add the user message
    const userMessage: Message = {
      id: generateId(),
      role: 'user',
      content: text || (sendingDoc ? tr('chat.sentFile') : tr('chat.sentImage')),
      timestamp: Date.now(),
      imageUrl: captureImageUrl ?? undefined,
    };

    setInput('');
    clearSelectedFile();
    if (stillToday()) setMessages((m) => [...m, userMessage]);
    setLoading(true);

    let imagePath: string | undefined;

    // Upload file first if present
    if (hasFile && selectedFile) {
      setUploading(true);
      try {
        const formData = new FormData();
        formData.append('file', selectedFile);
        // api.upload attaches the Bearer token — a bare fetch here 401'd
        // ("缺少认证令牌") once uploads became auth-gated
        const data = await api.upload<UploadResponse>('/upload/', formData);
        imagePath = data.path;

        // Update the user message with the server image path AND the
        // servable URL (the local data-URL preview is replaced so the bubble
        // renders the same source the reloaded history will use)
        setMessages((m) =>
          m.map((msg) =>
            msg.id === userMessage.id
              ? { ...msg, image_path: imagePath, imageUrl: data.url }
              : msg,
          ),
        );
      } catch (e: any) {
        const uploadErr: Message = {
          id: generateId(),
          role: 'assistant',
          content: tr('chat.uploadFail', { msg: e.message }),
          timestamp: Date.now(),
        };
        setMessages((m) => (stillToday() ? [...m, uploadErr] : m));
        setUploading(false);
        setLoading(false);
        return;
      }
      setUploading(false);
    }

    // Send message to the chat agent
    try {
      const res = await api.post<ChatResponse>('/agent/chat', {
        text: text || '',
        user_id: userId,
        image_path: sendingDoc ? undefined : imagePath,
        file_path: sendingDoc ? imagePath : undefined,
        tz_offset: TZ_OFFSET, // receipt-printed local times → stored as UTC
      });

      // attach the server row ids so either message can be deleted in place
      if (res.user_msg_id) {
        setMessages((m) => m.map((msg) => msg.id === userMessage.id ? { ...msg, serverId: res.user_msg_id } : msg));
      }

      // the agent may have switched the ACTIVE ledger (e.g. the currency-
      // mismatch ③ flow) — follow it so the top bar / ledgers page update
      if (res.ledger_id && user && res.ledger_id !== user.last_ledger_id) {
        if (user) updateUser({ ...user, last_ledger_id: res.ledger_id });
      }

      for (const key of AGENT_DATA_QUERY_KEYS) {
        queryClient.invalidateQueries({ queryKey: [key] });
      }

      const assistantMessage: Message = {
        id: generateId(),
        role: 'assistant',
        content: res.reply,
        timestamp: Date.now(),
        intent: res.intent,
        confidence: res.confidence,
        ledger_id: res.ledger_id,
        options: res.options?.length ? res.options : undefined,
        serverId: res.assistant_msg_id,
      };
      if (stillToday()) setMessages((m) => [...m, assistantMessage]);
    } catch (e: any) {
      const errMsg: Message = {
        id: generateId(),
        role: 'assistant',
        content: tr('chat.errorMsg', { msg: e.message }),
        timestamp: Date.now(),
      };
      if (stillToday()) setMessages((m) => [...m, errMsg]);
    } finally {
      setLoading(false);
      // New message landed in today's session — refresh the day list/count.
      refreshDates();
    }
  }

  // ─── Keyboard ──────────────────────────────────────────────────

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      send();
    }
  }

  // Auto-resize textarea
  useEffect(() => {
    const ta = textareaRef.current;
    if (ta) {
      ta.style.height = 'auto';
      ta.style.height = `${Math.min(ta.scrollHeight, 120)}px`;
    }
  }, [input]);

  // ─── Clear conversation ────────────────────────────────────────

  function clearConversation() {
    setMessages([]);
    setShowClearConfirm(false);
  }

  // ─── Suggestion click ──────────────────────────────────────────

  function handleSuggestion(text: string) {
    setInput(text);
    // Pass text directly so we don't wait for the state update
    send(text);
  }

  // ─── Input assist (local entity matching) + time hints ──────

  // Bidirectional match: the input contains a trigger (user typed it fully —
  // suggest the MISSING dimensions) or a trigger completes a ≥2-char input
  // (autocomplete direction). Pure local matching — zero per-keystroke cost.
  const assistChips = useMemo(() => {
    const q = input.trim().toLowerCase();
    if (q.length === 0 || entities.length === 0) return [];
    const chips: SuggestionCompletion[] = [];
    const seen = new Set<string>();
    for (const e of entities) {
      const t = e.trigger.toLowerCase();
      const hit = q.includes(t) || (q.length >= 2 && t.includes(q));
      if (!hit) continue;
      for (const c of e.completions) {
        if (!seen.has(c.label)) {
          seen.add(c.label);
          chips.push(c);
        }
      }
      if (chips.length >= 3) break;
    }
    return chips;
  }, [input, entities]);

  function insertCompletion(insert: string) {
    setInput((prev) => (prev.trim() ? `${prev.trimEnd()} ${insert}` : insert));
  }

  // ─── Render ────────────────────────────────────────────────────

  const canSend = input.trim().length > 0 || selectedFile !== null;
  const isBusy = loading || uploading;
  const todayKey = localDateKey(new Date());
  const isPastSession = activeDate !== todayKey;

  // One button per session — shared by the desktop sidebar and mobile strip
  const weekdayNames = tr('chat.weekdays').split(',');
  const sessionButton = (s: ChatSession, compact: boolean) => {
    const isToday = s.date === todayKey;
    const active = s.date === activeDate;
    const weekday = tr('chat.weekdayLabel', { d: weekdayNames[dateKeyToDate(s.date).getDay()] });
    if (compact) {
      return (
        <button
          key={s.date}
          onClick={() => selectDate(s.date)}
          className={cn(
            'flex-shrink-0 px-3 py-1.5 rounded-full text-xs whitespace-nowrap border transition-colors',
            active
              ? 'bg-blue-600/25 border-blue-500/40 text-blue-300'
              : 'border-border text-gray-400 active:bg-surface-muted',
          )}
        >
          {isToday ? `${tr('common.today')} · ${s.count}` : `${fmtSessionLabel(s.date)} · ${s.count}`}
        </button>
      );
    }
    return (
      <button
        key={s.date}
        onClick={() => selectDate(s.date)}
        className={cn(
          'flex items-center justify-between gap-2 px-2.5 py-2 rounded-lg text-left text-sm transition-colors',
          active
            ? 'bg-blue-600/20 text-blue-300'
            : 'text-gray-400 hover:bg-surface-muted hover:text-gray-200',
        )}
      >
        <span className="min-w-0">
          <span className="block truncate">{isToday ? tr('common.today') : fmtSessionLabel(s.date)}</span>
          <span className="block text-[10px] text-gray-600">{isToday ? tr('chat.currentSession') : weekday}</span>
        </span>
        <span className="text-[10px] text-gray-600 tabular-nums flex-shrink-0">{s.count}</span>
      </button>
    );
  };

  return (
    <div className="flex h-full relative md:gap-4">
      {/* ── Session sidebar (desktop) — one entry per day with messages ── */}
      <aside className="hidden md:flex w-48 flex-shrink-0 flex-col gap-1 overflow-y-auto pr-2 border-r border-border">
        <div className="flex items-center gap-1.5 px-2 pt-1 pb-2 text-xs font-medium text-gray-500 uppercase tracking-wide select-none">
          <CalendarDays className="w-3.5 h-3.5" />
          {tr('chat.history')}
        </div>
        {sessions.map((s) => sessionButton(s, false))}
        {!datesLoading && sessions.length === 0 && (
          <p className="px-2 text-xs text-gray-600">{tr('chat.noHistory')}</p>
        )}
      </aside>

      <div className="flex flex-col h-full flex-1 min-w-0 relative max-w-[51rem] mx-auto">
      {/* ── Header ─────────────────────────────────────────────── */}
      <div className="flex items-center justify-between mb-4 flex-shrink-0">
        <div className="flex items-center gap-2 md:gap-3">
          <div className="w-8 h-8 md:w-9 md:h-9 rounded-lg bg-blue-600/20 flex items-center justify-center">
            <Bot className="w-4 h-4 md:w-5 md:h-5 text-blue-400" />
          </div>
          <div>
            <h1 className="text-base md:text-lg font-semibold text-gray-100">{tr('chat.title')}</h1>
            <p className="text-xs text-gray-500 hidden sm:block">
              {isPastSession ? tr('chat.pastSession', { label: fmtSessionLabel(activeDate) }) : tr('chat.subtitle')}
            </p>
          </div>
        </div>

        {messages.length > 0 && !isBusy && (
          <div className="relative">
            {showClearConfirm ? (
              <div className="flex items-center gap-2">
                <span className="text-xs text-gray-400">{tr('chat.clearAsk')}</span>
                <button
                  onClick={clearConversation}
                  className="px-2.5 py-1 text-xs bg-red-500/20 text-red-400 rounded-md hover:bg-red-500/30 transition-colors"
                >
                  {tr('chat.yes')}
                </button>
                <button
                  onClick={() => setShowClearConfirm(false)}
                  className="px-2.5 py-1 text-xs bg-surface-muted text-gray-300 rounded-md hover:bg-surface-light transition-colors"
                >
                  {tr('chat.no')}
                </button>
              </div>
            ) : (
              <button
                onClick={() => setShowClearConfirm(true)}
                className="p-2 text-gray-500 hover:text-gray-300 hover:bg-surface-muted rounded-lg transition-colors"
                title={tr('chat.clearTitle')}
                aria-label={tr('chat.clearTitle')}
              >
                <Trash2 className="w-4 h-4" />
              </button>
            )}
          </div>
        )}
      </div>

      {/* ── Messages ───────────────────────────────────────────── */}
      {/* ── Session strip (mobile) ── */}
      {(sessions.length > 0 || isPastSession) && (
        <div className="md:hidden flex items-center gap-2 overflow-x-auto pb-2 -mx-1 px-1 flex-shrink-0">
          {isPastSession && (
            <button
              onClick={() => selectDate(todayKey)}
              className="flex-shrink-0 px-3 py-1.5 rounded-full text-xs whitespace-nowrap border border-blue-500/40 bg-blue-600/25 text-blue-300"
            >
              {tr('chat.backToToday')}
            </button>
          )}
          {sessions.map((s) => sessionButton(s, true))}
        </div>
      )}

      <div
        ref={messagesContainerRef}
        onScroll={handleScroll}
        className="flex-1 overflow-y-auto space-y-1 pr-1 scroll-smooth"
      >
        {messages.length === 0 ? (
          /* ── Empty state ── */
          <div className="flex flex-col items-center justify-center h-full text-center px-4">
            <div className="w-16 h-16 rounded-2xl bg-gradient-to-br from-blue-600/20 to-purple-600/20 flex items-center justify-center mb-5 ring-1 ring-white/5">
              <Bot className="w-8 h-8 text-blue-400" />
            </div>
            <h2 className="text-xl font-semibold text-gray-100 mb-2">
              {tr('chat.greeting')}
            </h2>
            <p className="text-sm text-gray-500 mb-8 max-w-md leading-relaxed">
              {tr('chat.blurb')}
            </p>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 w-full max-w-lg">
              {(suggestions.length > 0
                ? suggestions.map((s, i) => ({ label: s.label, text: s.text, icon: CHIP_ICONS[i % CHIP_ICONS.length] }))
                : SUGGESTIONS.map((s) => ({ label: tr(s.key), text: tr(s.key), icon: s.icon }))
              ).map((s) => {
                const Icon = s.icon;
                return (
                  <button
                    key={s.label}
                    onClick={() => handleSuggestion(s.text)}
                    className="flex items-center gap-2.5 px-4 py-3 bg-surface-light border border-border rounded-xl text-sm text-gray-300 hover:bg-surface-muted hover:text-gray-100 hover:border-gray-600 transition-all text-left group"
                  >
                    <Icon className="w-4 h-4 text-gray-500 group-hover:text-blue-400 transition-colors flex-shrink-0" />
                    <span className="truncate">{s.label}</span>
                  </button>
                );
              })}
            </div>
          </div>
        ) : (
          /* ── Message list ── */
          <>
            {messages.map((msg, idx) => {
              const prev = idx > 0 ? messages[idx - 1] : null;
              const isNewGroup =
                !prev ||
                prev.role !== msg.role ||
                msg.timestamp - prev.timestamp > 120_000;

              return (
                <div key={msg.id} className="flex flex-col">
                  {/* Timestamp group header */}
                  {isNewGroup && (
                    <div className="flex justify-center my-2">
                      <span className="text-[10px] text-gray-600 bg-surface-light px-2.5 py-1 rounded-full select-none">
                        {relativeTime(tr, msg.timestamp)}
                      </span>
                    </div>
                  )}

                  <div
                    className={cn(
                      'flex gap-3 group',
                      msg.role === 'user' ? 'justify-end' : 'justify-start',
                      // Extra top spacing when role switches
                      idx > 0 &&
                        messages[idx - 1].role !== msg.role &&
                        'mt-1.5',
                    )}
                  >
                    {/* ── Assistant avatar ── */}
                    {msg.role === 'assistant' && (
                      <div className="w-8 h-8 rounded-full bg-gradient-to-br from-blue-600/25 to-purple-600/25 flex items-center justify-center flex-shrink-0 mt-0.5 ring-1 ring-white/[0.06]">
                        <Bot className="w-4 h-4 text-blue-400" />
                      </div>
                    )}

                    <div
                      className={cn(
                        'flex flex-col max-w-[75%] min-w-0',
                        msg.role === 'user' && 'items-end',
                      )}
                    >
                      {/* ── Intent badge ── */}
                      {msg.role === 'assistant' &&
                        msg.intent &&
                        INTENT_BADGES[msg.intent] && (() => {
                          const badge = INTENT_BADGES[msg.intent];
                          const BadgeIcon = badge.icon;
                          return (
                            <div className="flex items-center gap-1.5 mb-1 px-0.5">
                              <span
                                className={cn(
                                  'inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium border',
                                  badge.color,
                                )}
                              >
                                <BadgeIcon className="w-3 h-3" />
                                {tr(badge.labelKey)}
                              </span>
                            </div>
                          );
                        })()}

                      {/* ── Bubble ── */}
                      <div
                        className={cn(
                          'rounded-2xl px-4 py-2.5 text-sm leading-relaxed whitespace-pre-wrap break-words',
                          msg.role === 'user'
                            ? 'bg-blue-600 text-white rounded-br-md'
                            : 'bg-surface-muted text-gray-200 rounded-bl-md',
                        )}
                      >
                        {/* Document attachment — PDF/CSV/Excel chip, click opens */}
                        {msg.imageUrl && DOC_EXT_RE.test(msg.imageUrl) ? (
                          <div className="mb-2">
                            <a
                              href={msg.imageUrl.endsWith('.pdf') ? msg.imageUrl : `${msg.imageUrl}?download=1`}
                              target="_blank"
                              rel="noreferrer"
                              className="inline-flex items-center gap-2 px-3 py-2 rounded-lg border border-border bg-surface-light text-sm hover:bg-surface-hover transition-colors"
                            >
                              <span>{msg.imageUrl.endsWith('.pdf') ? '📄' : '📊'}</span>
                              <span className="text-blue-400">{msg.imageUrl.endsWith('.pdf') ? tr('chat.statementPdf') : tr('chat.billFile')}</span>
                              <span className="text-xs text-gray-400">{msg.imageUrl.endsWith('.pdf') ? tr('chat.clickOpen') : tr('chat.clickDownload')}</span>
                            </a>
                          </div>
                        ) : msg.imageUrl && (
                          <div className="mb-2">
                            <img
                              src={`${msg.imageUrl}${msg.imageUrl.includes('?') ? '&' : '?'}size=thumb`}
                              alt={tr('chat.receiptAlt')}
                              className="w-32 h-32 object-cover rounded-lg border border-border cursor-zoom-in hover:opacity-90 transition-opacity"
                              loading="lazy"
                              onClick={() => setViewingImage(msg.imageUrl!)}
                            />
                          </div>
                        )}
                        {msg.content}
                      </div>

                      {/* ── HITL clarify quick options (last message only) ── */}
                      {msg.role === 'assistant' &&
                        msg.options &&
                        msg.options.length > 0 &&
                        idx === messages.length - 1 &&
                        !isBusy &&
                        !isPastSession && (
                          <div className="flex flex-wrap gap-1.5 ml-11 mt-1">
                            {msg.options.map((opt) => (
                              <button
                                key={opt.value}
                                onClick={() => handleSuggestion(opt.value)}
                                className="px-3 py-1.5 rounded-lg text-xs border border-blue-500/40 bg-blue-600/15 text-blue-300 hover:bg-blue-600/30 hover:border-blue-500/60 transition-colors"
                              >
                                {opt.label}
                              </button>
                            ))}
                          </div>
                        )}

                      {/* ── Delete this message ── */}
                      {msg.serverId != null && !isPastSession && (
                        <button
                          className={cn(
                            'text-gray-600 hover:text-red-400 transition-colors p-0.5 self-end',
                            msg.role === 'user' ? 'mr-14' : 'ml-14',
                          )}
                          title={tr('chat.deleteMsg')}
                          aria-label={tr('chat.deleteMsg')}
                          disabled={delMsg.isPending}
                          onClick={() => {
                            if (window.confirm(tr('chat.deleteMsgConfirm'))) delMsg.mutate(msg);
                          }}
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      )}

                      {/* ── Hover timestamp ── */}
                      <span
                        className={cn(
                          'text-[10px] text-gray-600 mt-0.5 opacity-0 group-hover:opacity-100 transition-opacity select-none px-0.5',
                          msg.role === 'user' ? 'text-right' : 'text-left',
                        )}
                      >
                        {absoluteTime(msg.timestamp)}
                      </span>
                    </div>

                    {/* ── User avatar ── */}
                    {msg.role === 'user' && (
                      <div className="w-8 h-8 rounded-full bg-gradient-to-br from-blue-500 to-blue-600 flex items-center justify-center flex-shrink-0 mt-0.5 ring-1 ring-white/10 shadow-sm shadow-blue-500/30">
                        <span className="text-[11px] font-bold text-white select-none">
                          M
                        </span>
                      </div>
                    )}
                  </div>
                </div>
              );
            })}

            {/* ── Typing indicator ── */}
            {loading && (
              <div className="flex gap-3 mt-2">
                <div className="w-8 h-8 rounded-full bg-gradient-to-br from-blue-600/25 to-purple-600/25 flex items-center justify-center flex-shrink-0 mt-0.5 ring-1 ring-white/[0.06]">
                  <Bot className="w-4 h-4 text-blue-400" />
                </div>
                <div className="bg-surface-muted rounded-2xl rounded-bl-md px-5 py-3.5">
                  <div className="flex items-center gap-1">
                    <span className="w-2 h-2 bg-gray-400 rounded-full animate-bounce [animation-delay:0ms]" />
                    <span className="w-2 h-2 bg-gray-400 rounded-full animate-bounce [animation-delay:150ms]" />
                    <span className="w-2 h-2 bg-gray-400 rounded-full animate-bounce [animation-delay:300ms]" />
                  </div>
                </div>
              </div>
            )}

            <div ref={messagesEndRef} />
          </>
        )}
      </div>

      {/* ── Input area ─────────────────────────────────────────── */}
      <div className="mt-4 flex-shrink-0 space-y-2">
        {/* Assist chips (while typing) / time hints (idle) */}
        {(assistChips.length > 0 || (hints.length > 0 && !hintsDismissed && input.trim().length === 0)) && (
          <div className="flex items-center gap-1.5 flex-wrap px-1">
            {assistChips.length > 0
              ? assistChips.map((c) => (
                  <button
                    key={`assist-${c.label}`}
                    onClick={() => insertCompletion(c.insert)}
                    className="px-2.5 py-1 rounded-full text-xs border border-border bg-surface-light text-gray-400 hover:text-blue-300 hover:border-blue-500/40 transition-colors"
                  >
                    + {c.label}
                  </button>
                ))
              : hints.map((h) => (
                  <button
                    key={`hint-${h.label}`}
                    onClick={() => setInput(h.text)}
                    className="flex items-center gap-1 px-2.5 py-1 rounded-full text-xs border border-amber-500/30 bg-amber-500/10 text-amber-300/90 hover:border-amber-500/50 hover:text-amber-300 transition-colors"
                  >
                    <Clock className="w-3 h-3 flex-shrink-0" />
                    <span className="truncate max-w-[220px]">{h.label}</span>
                  </button>
                ))}
            {assistChips.length === 0 && (
              <button
                onClick={() => setHintsDismissed(true)}
                className="p-1 text-gray-600 hover:text-gray-400 transition-colors"
                aria-label={tr('chat.hintsOffAria')}
                title={tr('chat.hintsOff')}
              >
                <X className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
        )}

        {/* Attachment preview bar (image thumbnail or document chip) */}
        {(imagePreview || isDocFile(selectedFile)) && (
          <div className="flex items-center gap-2.5 bg-surface-light border border-border rounded-lg p-2 animate-in fade-in">
            {imagePreview ? (
              <img
                src={imagePreview}
                alt={tr('chat.previewAlt')}
                className="h-11 w-11 rounded-md object-cover border border-border flex-shrink-0"
              />
            ) : (
              <span className="h-11 w-11 rounded-md border border-border bg-surface flex items-center justify-center flex-shrink-0">{selectedFile && (selectedFile.type === 'application/pdf' || /\.pdf$/i.test(selectedFile.name)) ? '📄' : '📊'}</span>
            )}
            <span className="text-xs text-gray-400 truncate flex-1">
              {selectedFile?.name}
            </span>
            {uploading ? (
              <div className="flex items-center gap-1.5 text-xs text-blue-400 flex-shrink-0">
                <svg
                  className="animate-spin h-3.5 w-3.5"
                  viewBox="0 0 24 24"
                  fill="none"
                >
                  <circle
                    className="opacity-25"
                    cx="12"
                    cy="12"
                    r="10"
                    stroke="currentColor"
                    strokeWidth="4"
                  />
                  <path
                    className="opacity-75"
                    fill="currentColor"
                    d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"
                  />
                </svg>
                <span>{tr('chat.uploading')}</span>
              </div>
            ) : (
              <button
                onClick={clearSelectedFile}
                className="p-1 text-gray-500 hover:text-red-400 hover:bg-surface-muted rounded transition-colors flex-shrink-0"
                title={tr('chat.removeImageTitle')}
                aria-label={tr('chat.removeImageAria')}
              >
                <X className="w-4 h-4" />
              </button>
            )}
          </div>
        )}

        {/* Input row */}
        <div className="flex items-end gap-2 bg-surface-light border border-border rounded-xl px-3 py-2 focus-within:border-blue-500/50 focus-within:ring-1 focus-within:ring-blue-500/20 transition-all">
          {/* Attachment button */}
          <button
            onClick={handleAttachClick}
            disabled={isBusy}
            className={cn(
              'p-2 rounded-lg transition-colors flex-shrink-0',
              isBusy
                ? 'text-gray-700 cursor-not-allowed'
                : 'text-gray-500 hover:text-blue-400 hover:bg-surface-muted',
            )}
            title={tr('chat.attachAria')}
            aria-label={tr('chat.attachAria')}
          >
            <Paperclip className="w-4 h-4" />
          </button>
          <input
            ref={fileInputRef}
            type="file"
            accept="image/jpeg,image/png,image/webp,application/pdf,.csv,.xlsx,.xls"
            onChange={handleFileSelect}
            className="hidden"
          />

          {/* Textarea */}
          <textarea
            ref={textareaRef}
            className="flex-1 bg-transparent border-none outline-none resize-none text-sm text-gray-100 placeholder-gray-500 py-1.5 max-h-[120px] leading-relaxed"
            placeholder={
              isBusy
                ? uploading
                  ? tr('chat.phUploading')
                  : tr('chat.phWaiting')
                : isPastSession
                  ? tr('chat.phPast')
                  : tr('chat.phIdle')
            }
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={handleKeyDown}
            rows={1}
            disabled={isBusy}
          />

          {/* Send button */}
          <button
            onClick={() => send()}
            disabled={!canSend || isBusy}
            className={cn(
              'p-2 rounded-lg transition-all duration-150 flex-shrink-0',
              canSend && !isBusy
                ? 'bg-blue-600 text-white hover:bg-blue-500 shadow-lg shadow-blue-600/20 active:scale-95'
                : 'text-gray-600',
            )}
            aria-label={tr('chat.sendAria')}
          >
            {uploading ? (
              <svg
                className="animate-spin h-4 w-4"
                viewBox="0 0 24 24"
                fill="none"
              >
                <circle
                  className="opacity-25"
                  cx="12"
                  cy="12"
                  r="10"
                  stroke="currentColor"
                  strokeWidth="4"
                />
                <path
                  className="opacity-75"
                  fill="currentColor"
                  d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"
                />
              </svg>
            ) : (
              <Send className="w-4 h-4" />
            )}
          </button>
        </div>

        {/* Small helper text — hidden while the keyboard is open so the
            input pill sits flush on top of the keyboard */}
        {!keyboardOpen && (
          <p className="text-[10px] text-gray-600 text-center select-none">
            {tr('chat.disclaimer')}
          </p>
        )}
      </div>
      </div>

      {/* Full-size image viewer — click backdrop to close (image taps don't) */}
      {viewingImage && (
        <ImageViewer url={viewingImage} onClose={() => setViewingImage(null)} />
      )}
    </div>
  );
}
