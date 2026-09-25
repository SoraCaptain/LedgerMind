import { useState, useRef, useEffect, useCallback } from 'react';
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
} from 'lucide-react';
import { api } from '../lib/api';
import { useUserId } from '../lib/auth';
import { cn } from '../lib/utils';
import { useVisualViewport } from '../lib/hooks';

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
}

interface ChatResponse {
  reply: string;
  intent?: string;
  confidence?: number;
  ledger_id?: number;
  needs_ledger?: boolean;
}

interface UploadResponse {
  path: string;
  filename: string;
}

/** Item shape of GET /api/v1/agent/history (ascending, oldest → newest) */
interface ChatHistoryItem {
  id: number;
  role: 'user' | 'assistant';
  content: string;
  intent: string | null;
  created_at: string;
}

// ─── Helpers ─────────────────────────────────────────────────────────

function relativeTime(ts: number): string {
  const diff = Date.now() - ts;
  const sec = Math.floor(diff / 1000);
  if (sec < 10) return 'just now';
  if (sec < 60) return `${sec}s ago`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}m ago`;
  const hr = Math.floor(min / 60);
  if (hr < 24) return `${hr}h ago`;
  const day = Math.floor(hr / 24);
  if (day < 30) return `${day}d ago`;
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

const SUGGESTIONS = [
  { label: '支出 饮食 50 HKD 支付宝', icon: Wallet },
  { label: '本月汇总', icon: BarChart3 },
  { label: '我的账户', icon: Search },
  { label: '最近的交易', icon: Image },
  { label: '支出 交通 100 HKD 八达通', icon: Wallet },
];

const INTENT_BADGES: Record<
  string,
  { label: string; color: string; icon: React.ElementType }
> = {
  record: {
    label: 'recorded',
    color: 'text-emerald-400 border-emerald-500/30',
    icon: CheckCircle2,
  },
  query: {
    label: 'query',
    color: 'text-blue-400 border-blue-500/30',
    icon: Search,
  },
  report: {
    label: 'report',
    color: 'text-amber-400 border-amber-500/30',
    icon: BarChart3,
  },
  clarify: {
    label: 'clarify',
    color: 'text-purple-400 border-purple-500/30',
    icon: AlertCircle,
  },
};

// ─── Component ───────────────────────────────────────────────────────

export function Chat() {
  // State
  const userId = useUserId();
  const { keyboardOpen } = useVisualViewport();
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [imagePreview, setImagePreview] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const [showClearConfirm, setShowClearConfirm] = useState(false);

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

  useEffect(() => {
    let cancelled = false;

    api
      .get<ChatHistoryItem[]>(`/agent/history?user_id=${userId}&limit=50`)
      .then((history) => {
        if (cancelled) return;
        const loaded: Message[] = history.map((h) => {
          const ts = Date.parse(h.created_at);
          return {
            id: String(h.id),
            role: h.role,
            content: h.content,
            timestamp: Number.isNaN(ts) ? 0 : ts,
            intent: h.intent ?? undefined,
          };
        });
        // Seed initial state only — never clobber messages already sent.
        setMessages((existing) => (existing.length > 0 ? existing : loaded));
      })
      .catch((e) => {
        console.warn('Failed to load chat history:', e);
      });

    return () => {
      cancelled = true;
    };
  }, []);

  // ─── File handling ─────────────────────────────────────────────

  const handleFileSelect = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;

    // Validate type
    const allowed = ['image/jpeg', 'image/png', 'image/webp'];
    if (!allowed.includes(file.type)) {
      alert('Please select a JPEG, PNG, or WebP image.');
      return;
    }

    // Validate size (10 MB)
    if (file.size > 10 * 1024 * 1024) {
      alert('Image must be smaller than 10 MB.');
      return;
    }

    setSelectedFile(file);
    const reader = new FileReader();
    reader.onload = (ev) => setImagePreview(ev.target?.result as string);
    reader.readAsDataURL(file);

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

    // Capture image data URL before clearing state
    const captureImageUrl = imagePreview;

    // Optimistically add the user message
    const userMessage: Message = {
      id: generateId(),
      role: 'user',
      content: text || '(sent an image)',
      timestamp: Date.now(),
      imageUrl: captureImageUrl ?? undefined,
    };

    setInput('');
    clearSelectedFile();
    setMessages((m) => [...m, userMessage]);
    setLoading(true);

    let imagePath: string | undefined;

    // Upload file first if present
    if (hasFile && selectedFile) {
      setUploading(true);
      try {
        const formData = new FormData();
        formData.append('file', selectedFile);
        const res = await fetch('/api/v1/upload', {
          method: 'POST',
          body: formData,
        });
        if (!res.ok) {
          const errText = await res.text().catch(() => 'Unknown error');
          throw new Error(errText || `HTTP ${res.status}`);
        }
        const data: UploadResponse = await res.json();
        imagePath = data.path;

        // Update the user message with the server image path
        setMessages((m) =>
          m.map((msg) =>
            msg.id === userMessage.id
              ? { ...msg, image_path: imagePath }
              : msg,
          ),
        );
      } catch (e: any) {
        const uploadErr: Message = {
          id: generateId(),
          role: 'assistant',
          content: `⚠️ Image upload failed: ${e.message}. Try sending without the image.`,
          timestamp: Date.now(),
        };
        setMessages((m) => [...m, uploadErr]);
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
        image_path: imagePath,
      });

      const assistantMessage: Message = {
        id: generateId(),
        role: 'assistant',
        content: res.reply,
        timestamp: Date.now(),
        intent: res.intent,
        confidence: res.confidence,
        ledger_id: res.ledger_id,
      };
      setMessages((m) => [...m, assistantMessage]);
    } catch (e: any) {
      const errMsg: Message = {
        id: generateId(),
        role: 'assistant',
        content: `Error: ${e.message}`,
        timestamp: Date.now(),
      };
      setMessages((m) => [...m, errMsg]);
    } finally {
      setLoading(false);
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

  // ─── Render ────────────────────────────────────────────────────

  const canSend = input.trim().length > 0 || selectedFile !== null;
  const isBusy = loading || uploading;

  return (
    <div className="flex flex-col h-full max-w-4xl mx-auto relative">
      {/* ── Header ─────────────────────────────────────────────── */}
      <div className="flex items-center justify-between mb-4 flex-shrink-0">
        <div className="flex items-center gap-2 md:gap-3">
          <div className="w-8 h-8 md:w-9 md:h-9 rounded-lg bg-blue-600/20 flex items-center justify-center">
            <Bot className="w-4 h-4 md:w-5 md:h-5 text-blue-400" />
          </div>
          <div>
            <h1 className="text-base md:text-lg font-semibold text-gray-100">AI Assistant</h1>
            <p className="text-xs text-gray-500 hidden sm:block">
              Ask me anything about your finances
            </p>
          </div>
        </div>

        {messages.length > 0 && !isBusy && (
          <div className="relative">
            {showClearConfirm ? (
              <div className="flex items-center gap-2">
                <span className="text-xs text-gray-400">Clear all?</span>
                <button
                  onClick={clearConversation}
                  className="px-2.5 py-1 text-xs bg-red-500/20 text-red-400 rounded-md hover:bg-red-500/30 transition-colors"
                >
                  Yes
                </button>
                <button
                  onClick={() => setShowClearConfirm(false)}
                  className="px-2.5 py-1 text-xs bg-surface-muted text-gray-300 rounded-md hover:bg-surface-light transition-colors"
                >
                  No
                </button>
              </div>
            ) : (
              <button
                onClick={() => setShowClearConfirm(true)}
                className="p-2 text-gray-500 hover:text-gray-300 hover:bg-surface-muted rounded-lg transition-colors"
                title="Clear conversation"
                aria-label="Clear conversation"
              >
                <Trash2 className="w-4 h-4" />
              </button>
            )}
          </div>
        )}
      </div>

      {/* ── Messages ───────────────────────────────────────────── */}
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
              How can I help you today?
            </h2>
            <p className="text-sm text-gray-500 mb-8 max-w-md leading-relaxed">
              Ask me about your expenses, accounts, or just type naturally like
              you're chatting with your bookkeeper.
            </p>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 w-full max-w-lg">
              {SUGGESTIONS.map((s) => {
                const Icon = s.icon;
                return (
                  <button
                    key={s.label}
                    onClick={() => handleSuggestion(s.label)}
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
                        {relativeTime(msg.timestamp)}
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
                                {badge.label}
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
                        {/* Image attachment */}
                        {msg.imageUrl && (
                          <div className="mb-2">
                            <img
                              src={msg.imageUrl}
                              alt="Attached receipt"
                              className="max-w-full max-h-48 rounded-lg object-cover border border-border"
                              loading="lazy"
                            />
                          </div>
                        )}
                        {msg.content}
                      </div>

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
        {/* Image preview bar */}
        {imagePreview && (
          <div className="flex items-center gap-2.5 bg-surface-light border border-border rounded-lg p-2 animate-in fade-in">
            <img
              src={imagePreview}
              alt="Preview"
              className="h-11 w-11 rounded-md object-cover border border-border flex-shrink-0"
            />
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
                <span>Uploading…</span>
              </div>
            ) : (
              <button
                onClick={clearSelectedFile}
                className="p-1 text-gray-500 hover:text-red-400 hover:bg-surface-muted rounded transition-colors flex-shrink-0"
                title="Remove image"
                aria-label="Remove attached image"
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
            title="Attach image (JPEG, PNG, WebP)"
            aria-label="Attach image"
          >
            <Paperclip className="w-4 h-4" />
          </button>
          <input
            ref={fileInputRef}
            type="file"
            accept="image/jpeg,image/png,image/webp"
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
                  ? 'Uploading image…'
                  : 'Waiting for response…'
                : 'Type a message… (Shift+Enter for new line)'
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
            aria-label="Send message"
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
            AI responses are generated — please verify important information.
          </p>
        )}
      </div>
    </div>
  );
}
