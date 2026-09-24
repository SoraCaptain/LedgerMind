import { AlertTriangle } from 'lucide-react';

interface ConfirmDialogProps {
  title: string;
  /** Supports \n line breaks */
  message: string;
  confirmText?: string;
  danger?: boolean;
  loading?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

/** Small modal dialog for destructive-action confirmation (no deps). */
export function ConfirmDialog({
  title,
  message,
  confirmText = '确认',
  danger = false,
  loading = false,
  onConfirm,
  onCancel,
}: ConfirmDialogProps) {
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60" onClick={() => !loading && onCancel()}>
      <div
        className="bg-surface border border-border rounded-lg p-5 w-[90%] max-w-sm shadow-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-2 mb-3">
          <AlertTriangle size={20} className={danger ? 'text-red-400' : 'text-blue-400'} />
          <h3 className="font-bold">{title}</h3>
        </div>
        <p className="text-sm text-gray-300 whitespace-pre-line mb-5">{message}</p>
        <div className="flex justify-end gap-2">
          <button
            className="px-4 py-1.5 rounded text-sm border border-border hover:bg-surface-muted disabled:opacity-50"
            onClick={onCancel}
            disabled={loading}
          >
            取消
          </button>
          <button
            className={`px-4 py-1.5 rounded text-sm text-white disabled:opacity-50 ${
              danger ? 'bg-red-600 hover:bg-red-500' : 'bg-blue-600 hover:bg-blue-500'
            }`}
            onClick={onConfirm}
            disabled={loading}
          >
            {loading ? '处理中…' : confirmText}
          </button>
        </div>
      </div>
    </div>
  );
}
