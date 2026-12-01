/**
 * User avatar self-service API client.
 *
 * Backend contract:
 *   PUT    /users/me/avatar   multipart, field name "avatar"  -> updated UserResponse
 *   DELETE /users/me/avatar                                   -> updated UserResponse
 *
 * On DELETE, the backend returns the placeholder string "/avatar.png" in
 * `avatar` — the UI must treat that as "no personal avatar" and fall back to
 * `company_avatar_url`. See utils/userAvatar.js for the resolution rule.
 */
import { API_BASE_URL } from '../config/api';
import { authenticatedFetch, authenticatedFetchJson } from '../utils/authenticatedFetch';

const AVATAR_ENDPOINT = `${API_BASE_URL}/users/me/avatar`;

const parseDetail = async (response) => {
  try {
    const body = await response.json();
    return body.detail || body.message || body.error || `Request failed (${response.status})`;
  } catch {
    return `Request failed (${response.status})`;
  }
};

export const uploadAvatar = async (file) => {
  const body = new FormData();
  body.set('avatar', file);

  const response = await authenticatedFetch(AVATAR_ENDPOINT, {
    method: 'PUT',
    body,
  });

  if (!response.ok) {
    throw new Error(await parseDetail(response));
  }
  return response.json();
};

export const deleteAvatar = async () => {
  return authenticatedFetchJson(AVATAR_ENDPOINT, { method: 'DELETE' });
};
