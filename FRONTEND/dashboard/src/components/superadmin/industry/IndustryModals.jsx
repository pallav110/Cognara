import React from 'react';
import { Upload, X, Download, FileText, Sparkles } from 'lucide-react';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../../../components/ui/dialog';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogHeader,
  AlertDialogTitle,
} from '../../../components/ui/alert-dialog';
import { Button } from '../../../components/ui/button';
import { Input } from '../../../components/ui/input';
import { Textarea } from '../../../components/ui/textarea';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../../../components/ui/select';
import { API_BASE_URL } from '../../../config/api';
import { authenticatedFetchJson } from '../../../utils/authenticatedFetch';

export const IndustryDeleteModal = ({ open, industry, onClose, onConfirm, isLoading }) => {
  if (!open || !industry) return null;

  return (
    <AlertDialog open={open} onOpenChange={onClose}>
      <AlertDialogContent className="bg-[#25262A] border border-[#383838] text-[#E5E7EB]">
        <AlertDialogHeader>
          <AlertDialogTitle className="text-[#E5E7EB]">Delete industry</AlertDialogTitle>
          <AlertDialogDescription className="text-[#9ca3af]">
            Are you sure you want to delete this industry?
            <div className="mt-2 font-medium text-[#E5E7EB]">
              {industry.name} ({industry.code})
            </div>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <div className="flex gap-3 justify-end">
          <AlertDialogCancel
            disabled={isLoading}
            className="!bg-[#2c2d31] !border-[#383838] !text-[#E5E7EB] hover:!bg-[#2d2f34] hover:!text-[#E5E7EB] focus-visible:!ring-[#8E51FF]/40"
          >
            Cancel
          </AlertDialogCancel>
          <AlertDialogAction
            onClick={onConfirm}
            disabled={isLoading}
            className="bg-red-600 hover:bg-red-700 disabled:opacity-50"
          >
            {isLoading ? 'Deleting...' : 'Delete'}
          </AlertDialogAction>
        </div>
      </AlertDialogContent>
    </AlertDialog>
  );
};


export const IndustryConfigureModal = ({
  open,
  configureModal,
  onClose,
  onSave,
  onCodeChange,
  onNameChange,
  onDescriptionChange,
  onFilesChange,
  onRemoveFile,
  onRemoveExistingFile,
  onStatusChange,
  validationErrors,
  isLoading,
}) => {
  if (!open || !configureModal?.industry) return null;
  const [isGeneratingAI, setIsGeneratingAI] = React.useState(false);

  const handleFileSelect = (e) => {
    const files = Array.from(e.target.files || []);
    files.forEach((file) => onFilesChange(file));
    e.target.value = '';
  };

  const fillWithAI = async () => {
    const industryName = (configureModal.name || '').trim();
    if (!industryName) return;

    try {
      setIsGeneratingAI(true);
      const response = await authenticatedFetchJson(
        `${API_BASE_URL}/superadmin/companies/ai-text-generation`,
        {
          method: 'POST',
          body: JSON.stringify({
            industry_name: industryName,
          }),
        }
      );

      const generatedText =
        response?.about_company ||
        response?.general_prompt ||
        response?.technical_prompt ||
        '';

      if (!generatedText) {
        throw new Error('No AI text was returned');
      }

      onDescriptionChange(generatedText);
    } catch (err) {
      console.error('Failed to generate AI text:', err);
      if (typeof window !== 'undefined') {
        window.dispatchEvent(
          new CustomEvent('alertNotification', {
            detail: {
              type: 'GENERIC_ERROR',
              data: {
                message: err?.message || 'Failed to generate AI text.',
                timestamp: new Date().toISOString(),
              },
            },
          })
        );
      }
    } finally {
      setIsGeneratingAI(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onClose}>
      <DialogContent className="!max-w-[650px] !w-[650px] !max-h-[85vh] overflow-hidden p-0 gap-0 [&>button]:hidden flex flex-col bg-[#25262A] border-[#383838] text-[#E5E7EB]">
        <DialogHeader className="shrink-0 px-6 py-4 border-b border-[#383838] flex flex-row items-center justify-between bg-[#25262A] z-10">
          <div>
            <DialogTitle className="text-lg font-semibold text-[#E5E7EB]">Edit Industry</DialogTitle>
          </div>
          <button type="button" onClick={onClose} className="p-2 rounded-md hover:bg-[#2d2f34] text-[#9ca3af] transition">
            <X className="w-4 h-4" />
          </button>
        </DialogHeader>

        <div className="flex-1 overflow-y-auto px-6 py-6 space-y-6">
          <div className="grid grid-cols-2 gap-5">
            <div className="space-y-1.5">
              <label className="text-[13px] font-semibold text-[#9ca3af]">Name <span className="text-red-500">*</span></label>
              <Input
                value={configureModal.name}
                onChange={(e) => onNameChange(e.target.value)}
                placeholder="Industry name"
                disabled={isLoading}
                className="bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
              />
            </div>

            <div className="space-y-1.5">
              <label className="text-[13px] font-semibold text-[#9ca3af]">Code <span className="text-red-500">*</span></label>
              <Input
                value={configureModal.code}
                onChange={(e) => onCodeChange(e.target.value)}
                placeholder="Industry code"
                disabled={isLoading}
                className="bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
              />
            </div>

            <div className="space-y-1.5">
              <label className="text-[13px] font-semibold text-[#9ca3af]">Status <span className="text-red-500">*</span></label>
              <Select value={configureModal.is_active ? 'active' : 'inactive'} onValueChange={onStatusChange}>
                <SelectTrigger disabled={isLoading} className="bg-[#1f2024] h-10 w-full border-[#3a3a42] text-[#E5E7EB] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0 focus-visible:border-[#8E51FF]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent className="z-[80] bg-[#25262A] border-[#383838] text-[#E5E7EB]">
                  <SelectItem value="active" className="text-[#E5E7EB] focus:bg-[#2d2f34] focus:text-[#E5E7EB]">Active</SelectItem>
                  <SelectItem value="inactive" className="text-[#E5E7EB] focus:bg-[#2d2f34] focus:text-[#E5E7EB]">Inactive</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>

          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <label className="text-[13px] font-semibold text-[#9ca3af]">About</label>
              {configureModal.name && (
                <button
                  type="button"
                  onClick={fillWithAI}
                  disabled={isLoading || isGeneratingAI}
                  className="text-[10px] font-bold text-[#8f1cf7] hover:text-[#7a15d4] flex items-center gap-1 uppercase tracking-wider group transition-all animate-in fade-in zoom-in-95 duration-200"
                >
                  <Sparkles className="w-3 h-3 group-hover:scale-110 transition-transform" />
                  {isGeneratingAI ? 'Generating AI text...' : 'Fill with AI text'}
                </button>
              )}
            </div>
            <Textarea
              value={configureModal.description}
              onChange={(e) => onDescriptionChange(e.target.value)}
              rows={8}
              placeholder="About this industry"
              disabled={isLoading}
              className="resize-y bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
            />
          </div>

          <div className="space-y-3 pt-2">
            <label className="text-[13px] font-semibold text-[#9ca3af]">Documents</label>
            <div className="space-y-3">
               <label className="cursor-pointer flex flex-col items-center justify-center h-16 border border-dashed border-[#3a3a42] rounded-lg hover:bg-[#2d2f34] transition-all group">
                  <div className="flex items-center">
                    <Upload className="w-5 h-5 text-[#71717a] group-hover:text-[#8f1cf7] mr-3" />
                    <p className="text-[11px] text-[#71717a] font-bold group-hover:text-[#9ca3af] uppercase">ADD DOCUMENTS</p>
                  </div>
                  <input type="file" multiple className="hidden" accept=".txt,.doc,.docx" onChange={handleFileSelect} disabled={isLoading} />
               </label>

               <div className="space-y-2 max-h-[250px] overflow-y-auto pr-1">
                  {configureModal.existingFiles?.map((file) => (
                    <div key={file.id} className="flex items-center justify-between p-3 bg-[#1f2024] rounded-lg border border-[#383838] group shadow-sm">
                      <div className="flex items-center gap-3 min-w-0">
                         <div className="w-8 h-8 rounded bg-[#2c2d31] border border-[#3a3a42] flex items-center justify-center shrink-0">
                            <FileText className="w-4 h-4 text-[#71717a]" />
                         </div>
                         <span className="text-[12px] text-[#9ca3af] font-medium truncate">{file.file_name}</span>
                      </div>
                      <div className="flex items-center gap-2">
                         <a href={file.file_url} target="_blank" rel="noreferrer" className="p-1.5 text-[#71717a] hover:text-[#8f1cf7] transition-colors"><Download className="w-4 h-4" /></a>
                         <button onClick={() => onRemoveExistingFile(file.id)} className="p-1.5 text-[#71717a] hover:text-red-500 transition-colors"><X className="w-4 h-4" /></button>
                      </div>
                    </div>
                  ))}
                  {configureModal.newFiles?.map((file, idx) => (
                    <div key={idx} className="flex items-center justify-between p-3 bg-[#8f1cf7]/5 rounded-lg border border-[#8f1cf7]/10 group shadow-sm">
                      <div className="flex items-center gap-3 min-w-0">
                         <div className="w-8 h-8 rounded bg-[#2c2d31] border border-[#8f1cf7]/10 flex items-center justify-center shrink-0">
                            <FileText className="w-4 h-4 text-[#8f1cf7]" />
                         </div>
                         <div>
                            <span className="text-[12px] text-[#E5E7EB] font-bold truncate block">{file.name}</span>
                            <span className="text-[10px] text-[#8f1cf7] font-semibold uppercase tracking-tighter italic">Pending Upload</span>
                         </div>
                      </div>
                      <button onClick={() => onRemoveFile(idx)} className="p-1.5 text-[#71717a] hover:text-red-500 transition-colors"><X className="w-4 h-4" /></button>
                    </div>
                  ))}
               </div>
            </div>
          </div>
        </div>
        <DialogFooter className="m-0 shrink-0 px-6 py-4 border-t border-[#383838] flex items-center justify-end gap-3 bg-[#1f2024]/60 z-10">
          <Button variant="ghost" onClick={onClose} disabled={isLoading} className="h-10 px-6 font-medium text-[#9ca3af] hover:bg-[#2d2f34] hover:text-[#E5E7EB]">Cancel</Button>
          <Button onClick={onSave} disabled={isLoading} className="!bg-[#8f1cf7] hover:!bg-[#7a15d4] h-10 px-8 font-bold shadow-sm text-white">
            {isLoading ? 'Saving...' : 'Save Updates'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};


export const IndustryAddModal = ({
  open,
  addModal,
  onClose,
  onSave,
  onCodeChange,
  onNameChange,
  onDescriptionChange,
  onFilesChange,
  onRemoveFile,
  isLoading,
  error,
}) => {
  if (!open) return null;
  const [isGeneratingAI, setIsGeneratingAI] = React.useState(false);

  const handleFileSelect = (e) => {
    const filesArray = Array.from(e.target.files || []);
    if (filesArray.length > 0) {
      onFilesChange(filesArray);
      e.target.value = '';
    }
  };

  const fillWithAI = async () => {
    const industryName = (addModal.name || '').trim();
    if (!industryName) return;

    try {
      setIsGeneratingAI(true);
      const response = await authenticatedFetchJson(
        `${API_BASE_URL}/superadmin/companies/ai-text-generation`,
        {
          method: 'POST',
          body: JSON.stringify({
            industry_name: industryName,
          }),
        }
      );

      const generatedText =
        response?.about_company ||
        response?.general_prompt ||
        response?.technical_prompt ||
        '';

      if (!generatedText) {
        throw new Error('No AI text was returned');
      }

      onDescriptionChange(generatedText);
    } catch (err) {
      console.error('Failed to generate AI text:', err);
      if (typeof window !== 'undefined') {
        window.dispatchEvent(
          new CustomEvent('alertNotification', {
            detail: {
              type: 'GENERIC_ERROR',
              data: {
                message: err?.message || 'Failed to generate AI text.',
                timestamp: new Date().toISOString(),
              },
            },
          })
        );
      }
    } finally {
      setIsGeneratingAI(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onClose}>
      <DialogContent className="!max-w-[650px] !w-[650px] !max-h-[85vh] overflow-hidden p-0 gap-0 [&>button]:hidden flex flex-col bg-[#25262A] border-[#383838] text-[#E5E7EB]">
        <DialogHeader className="shrink-0 px-6 py-4 border-b border-[#383838] flex flex-row items-center justify-between bg-[#25262A] z-10">
          <div>
            <DialogTitle className="text-lg font-semibold text-[#E5E7EB]">Create Industry</DialogTitle>
          </div>
          <button type="button" onClick={onClose} className="p-2 rounded-md hover:bg-[#2d2f34] text-[#9ca3af] transition">
            <X className="w-4 h-4" />
          </button>
        </DialogHeader>

        <div className="flex-1 overflow-y-auto px-6 py-6 space-y-6">
          {error && (
            <div className="bg-red-900/20 border border-red-800/50 rounded p-3 mb-4">
              <p className="text-sm text-red-400">{error}</p>
            </div>
          )}

          <div className="grid grid-cols-2 gap-5">
            <div className="space-y-1.5">
              <label className="text-[13px] font-semibold text-[#9ca3af]">Name <span className="text-red-500">*</span></label>
              <Input
                value={addModal.name}
                onChange={(e) => onNameChange(e.target.value)}
                placeholder="Industry name"
                disabled={isLoading}
                className="bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
              />
            </div>
            <div className="space-y-1.5">
              <label className="text-[13px] font-semibold text-[#9ca3af]">Code <span className="text-red-500">*</span></label>
              <Input
                value={addModal.code}
                onChange={(e) => onCodeChange(e.target.value)}
                placeholder="Industry code (e.g. marketing)"
                disabled={isLoading}
                className="bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
              />
            </div>
          </div>

          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <label className="text-[13px] font-semibold text-[#9ca3af]">About</label>
              {addModal.name && (
                <button
                  type="button"
                  onClick={fillWithAI}
                  disabled={isLoading || isGeneratingAI}
                  className="text-[10px] font-bold text-[#8f1cf7] hover:text-[#7a15d4] flex items-center gap-1 uppercase tracking-wider group transition-all animate-in fade-in zoom-in-95 duration-200"
                >
                  <Sparkles className="w-3 h-3 group-hover:scale-110 transition-transform" />
                  {isGeneratingAI ? 'Generating AI text...' : 'Fill with AI text'}
                </button>
              )}
            </div>
            <Textarea
              value={addModal.description}
              onChange={(e) => onDescriptionChange(e.target.value)}
              rows={8}
              placeholder="High-level description of this industry..."
              disabled={isLoading}
              className="resize-y bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
            />
          </div>

          <div className="space-y-3 pt-2">
            <label className="text-[13px] font-semibold text-[#9ca3af]">Documents</label>
            <div className="space-y-4">
                <label className="cursor-pointer flex flex-col items-center justify-center h-16 border border-dashed border-[#3a3a42] rounded-lg hover:bg-[#2d2f34] transition-all group">
                   <div className="flex items-center">
                     <Upload className="w-5 h-5 text-[#71717a] group-hover:text-[#8f1cf7] mr-3" />
                     <p className="text-[11px] text-[#71717a] font-bold group-hover:text-[#9ca3af] uppercase">ADD DOCUMENTS</p>
                   </div>
                   <input type="file" multiple className="hidden" accept="*" onChange={handleFileSelect} disabled={isLoading} />
                </label>

                <div className="space-y-2 max-h-[250px] overflow-y-auto pr-1">
                   {addModal.files?.map((file, idx) => (
                      <div key={idx} className="flex items-center justify-between p-3 bg-[#1f2024] rounded-lg border border-[#383838] group shadow-sm">
                         <div className="flex items-center gap-3 min-w-0">
                            <div className="w-8 h-8 rounded bg-[#2c2d31] border border-[#3a3a42] flex items-center justify-center shrink-0">
                               <FileText className="w-4 h-4 text-[#71717a]" />
                            </div>
                            <span className="text-[12px] text-[#9ca3af] font-medium truncate">{file.name}</span>
                         </div>
                         <button onClick={(e) => { e.preventDefault(); e.stopPropagation(); onRemoveFile(idx); }} className="p-1.5 text-[#71717a] hover:text-red-500 transition-colors">
                           <X className="w-4 h-4" />
                         </button>
                      </div>
                   ))}
                </div>
            </div>
          </div>
        </div>
        <DialogFooter className="m-0 shrink-0 px-6 py-4 border-t border-[#383838] flex flex-row items-center justify-end gap-3 bg-[#1f2024]/60 sticky bottom-0 z-10">
          <Button variant="ghost" onClick={onClose} disabled={isLoading} className="h-10 px-6 font-medium text-[#9ca3af] hover:bg-[#2d2f34] hover:text-[#E5E7EB]">Cancel</Button>
          <Button onClick={onSave} disabled={isLoading} className="!bg-[#8f1cf7] hover:!bg-[#7a15d4] h-10 px-8 font-bold shadow-sm text-white">
            {isLoading ? 'Creating...' : 'Create Industry'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};
