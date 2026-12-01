/**
 * Resolve the avatar URL to show for a user.
 *
 *   user.avatar (personal override) > user.company_avatar_url > fallback
 *
 * The backend returns the literal string "/avatar.png" on `User.avatar` when no
 * personal avatar is set (notably the response of DELETE /users/me/avatar), so
 * that value is treated as empty and skipped.
 */
const PLACEHOLDER_AVATAR = '/avatar.png';

const isPersonalAvatar = (value) => {
  if (typeof value !== 'string') return false;
  const trimmed = value.trim();
  return trimmed.length > 0 && trimmed !== PLACEHOLDER_AVATAR;
};

export const resolveUserAvatar = (user, fallback = '/proactive.png') => {
  if (!user) return fallback;
  if (isPersonalAvatar(user.avatar)) return user.avatar;
  const companyAvatar = user.company_avatar_url || user.companyAvatarUrl;
  if (typeof companyAvatar === 'string' && companyAvatar.trim()) return companyAvatar;
  return fallback;
};
