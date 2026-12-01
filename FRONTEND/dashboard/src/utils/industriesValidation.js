import * as Yup from 'yup';

// Allowed file types
const ALLOWED_FILE_TYPES = ['text/plain', 'application/msword', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'];
const ALLOWED_FILE_EXTENSIONS = ['.txt', '.doc', '.docx'];

export const industryValidationSchema = Yup.object({
  code: Yup.string()
    .required('Industry code is required')
    .min(2, 'Code must be at least 2 characters')
    .max(50, 'Code must be at most 50 characters')
    .matches(/^[A-Z0-9_-]+$/i, 'Code can only contain letters, numbers, hyphens, and underscores'),
  
  name: Yup.string()
    .required('Industry name is required')
    .min(2, 'Name must be at least 2 characters')
    .max(100, 'Name must be at most 100 characters'),
  
  description: Yup.string()
    .nullable()
    .test('description-min', 'Description must be at least 10 characters if provided', (value) => {
      if (!value || value.trim().length === 0) return true; // Allow empty
      return value.trim().length >= 10; // Require min 10 if provided
    })
    .max(1000, 'Description must be at most 1000 characters'),
  
  files: Yup.array()
    .of(
      Yup.object({
        file: Yup.mixed()
          .required('File is required')
          .test('file-type', 'Only .txt and .doc/.docx files are allowed', (value) => {
            if (!value) return false;
            return ALLOWED_FILE_TYPES.includes(value.type) || 
                   ALLOWED_FILE_EXTENSIONS.some(ext => value.name.toLowerCase().endsWith(ext));
          })
          .test('file-size', 'File size must be less than 5MB', (value) => {
            if (!value) return false;
            return value.size <= 5 * 1024 * 1024; // 5MB
          }),
        name: Yup.string(),
      })
    ),
}).test('description-or-files', 'Either a description or at least one file is required', function(values) {
  const { description, files } = values;
  const hasDescription = description && description.trim().length > 0;
  const hasFiles = files && files.length > 0;
  return hasDescription || hasFiles;
});

export const validateIndustry = async (data) => {
  try {
    await industryValidationSchema.validate(data, { abortEarly: false });
    return { valid: true, errors: {} };
  } catch (err) {
    const errors = {};
    if (err.inner) {
      err.inner.forEach((error) => {
        errors[error.path] = error.message;
      });
    } else {
      errors.general = err.message;
    }
    return { valid: false, errors };
  }
};

export const getFileValidationError = (file) => {
  if (!file) return null;
  
  // Check file type
  if (!ALLOWED_FILE_TYPES.includes(file.type) && 
      !ALLOWED_FILE_EXTENSIONS.some(ext => file.name.toLowerCase().endsWith(ext))) {
    return 'Only .txt and .doc/.docx files are allowed';
  }
  
  // Check file size (5MB)
  if (file.size > 5 * 1024 * 1024) {
    return 'File size must be less than 5MB';
  }
  
  return null;
};
