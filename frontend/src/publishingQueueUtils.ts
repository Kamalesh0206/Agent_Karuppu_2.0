export interface FilterableQueueItem {
  id: number;
  post_id: number;
  account_id: number;
  status: string;
  current_step?: string | null;
  post?: {
    id?: number;
    caption?: string | null;
    filename?: string | null;
    media_type?: string | null;
  };
  account?: {
    id?: number;
    instagram_username?: string | null;
    business_name?: string | null;
    group_name?: string | null;
  };
}

const TERMINAL_STATUSES = ['SUCCESS', 'COMPLETED', 'FAILED', 'CANCELLED', 'ERROR'];

export const isQueueSuccess = (status: string): boolean => {
  const s = (status || '').toUpperCase();
  return s === 'SUCCESS' || s === 'COMPLETED';
};

export const isQueueCancelled = (status: string): boolean => {
  return (status || '').toUpperCase() === 'CANCELLED';
};

export const isQueueFailed = (status: string): boolean => {
  const s = (status || '').toUpperCase();
  return s === 'FAILED' || s === 'CANCELLED' || s === 'ERROR';
};

export const isQueuePending = (status: string): boolean => {
  const s = (status || '').toUpperCase();
  return ['QUEUED', 'WAITING', 'PREPARING', 'PENDING', 'PENDING QUEUE SLOT', 'RETRYING'].includes(s);
};

export const isQueuePublishingInFlight = (status: string): boolean => {
  return (status || '').toUpperCase() === 'PUBLISHING';
};

export const isQueueInProgress = (status: string): boolean => {
  const s = (status || '').toUpperCase();
  if (TERMINAL_STATUSES.includes(s)) return false;
  return [
    'WAITING',
    'PREPARING',
    'UPLOADING',
    'CONTAINER CREATED',
    'DOWNLOADING',
    'VALIDATING',
    'CREATING_CONTAINER',
    'WAITING_CONTAINER',
    'PUBLISHING',
    'RETRYING',
    'QUEUED',
    'PENDING',
    'PENDING QUEUE SLOT',
  ].includes(s);
};

export const canCancelQueueItem = (status: string): boolean => {
  return isQueueInProgress(status) && !isQueuePublishingInFlight(status);
};

/**
 * Pure filter for publishing queue items.
 * Matches Instagram username, business name, workspace/group, job ID, post ID,
 * caption, filename, media type, status, and current step without mutating any item.
 */
export const filterQueueItems = <T extends FilterableQueueItem>(
  items: T[],
  rawQuery: string
): T[] => {
  const query = (rawQuery || '').toLowerCase().trim();
  if (!query) return items;

  const normalizedQuery = query.startsWith('#') ? query.slice(1) : query;

  return items.filter((item) => {
    const fields = [
      String(item.id),
      `#${item.id}`,
      String(item.post_id),
      `post ${item.post_id}`,
      `post:${item.post_id}`,
      item.account?.instagram_username || '',
      `@${item.account?.instagram_username || ''}`,
      item.account?.business_name || '',
      item.account?.group_name || '',
      item.post?.caption || '',
      item.post?.filename || '',
      item.post?.media_type || '',
      item.status || '',
      item.current_step || '',
    ];

    return fields.some((field) => {
      const lower = field.toLowerCase();
      return lower.includes(query) || (normalizedQuery.length > 0 && lower.includes(normalizedQuery));
    });
  });
};
