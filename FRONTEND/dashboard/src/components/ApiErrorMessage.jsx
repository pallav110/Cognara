import React from 'react';
import { formatApiErrorDetail } from '../utils/apiErrorUtils';

/**
 * Renders any FastAPI / backend error shape as safe text (never [object Object]).
 */
export default function ApiErrorMessage({
  error,
  fallback = 'Something went wrong',
  className = 'text-sm text-red-500',
  as: Tag = 'p',
}) {
  const text = formatApiErrorDetail(
    error?.detail ?? error?.message ?? error?.body ?? error,
    fallback,
  );
  return <Tag className={className}>{text}</Tag>;
}
