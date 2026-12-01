/**
 * Shared document-type helpers used by the citation pipeline (viewer, chips,
 * sources modal). Keeps every surface agreeing on which file kinds are PDF,
 * text-renderable, or binary-office fallback.
 */

const TEXT_EXTENSIONS = new Set(['.md', '.markdown', '.csv', '.txt']);
const BINARY_EXTENSIONS = new Set(['.docx', '.xlsx', '.pptx']);

export const fileExtension = (filename) => {
  const name = String(filename || '');
  const dot = name.lastIndexOf('.');
  return dot > 0 ? `.${name.slice(dot + 1).toLowerCase()}` : '';
};

export const isPdf = (filename) => fileExtension(filename) === '.pdf';
export const isTextFile = (filename) => TEXT_EXTENSIONS.has(fileExtension(filename));
export const isBinaryFile = (filename) => BINARY_EXTENSIONS.has(fileExtension(filename));

export const documentTypeLabel = (filename) => {
  if (isPdf(filename)) return 'PDF';
  if (isTextFile(filename)) return 'Text';
  if (isBinaryFile(filename)) return 'Office';
  return 'Document';
};
