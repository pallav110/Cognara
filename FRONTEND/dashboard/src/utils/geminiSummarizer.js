import { API_BASE_URL } from '../config/api';
import { getAuthHeader } from './tokenManager';

/**
 * Generate a concise chat session title (≤ 6 words).
 * Calls the backend endpoint to avoid exposing API keys in the client bundle.
 * Falls back to a simple word-based title if the backend call fails.
 */
export const summarizeMessageWithGemini = async (message) => {
  if (!message || !message.trim()) return "New Chat";

  try {
    const response = await fetch(`${API_BASE_URL}/generate-session-title`, {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/json',
        ...getAuthHeader(),
      },
      body: JSON.stringify({ query: message.trim() }),
    });

    if (!response.ok) {
      throw new Error(`Generate title API error: ${response.status}`);
    }

    const data = await response.json();
    const title = data?.title || '';

    if (!title) {
      return fallbackSummarization(message);
    }

    return title.split(/\s+/).slice(0, 6).join(' ');
  } catch (err) {
    console.warn('Backend title generation failed, using fallback:', err.message);
    return fallbackSummarization(message);
  }
};

const fallbackSummarization = (message) => {
  const words = message.trim().split(/\s+/).slice(0, 6);
  return words.join(' ');
};
