import React, { useMemo, useState } from 'react';
import { FolderTree, Shield, Trash2, Plus, Settings, FileText } from 'lucide-react';
import { useAuth } from '../../../contexts/AuthContext';
import { Button } from '../../../components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '../../../components/ui/card';
import { Input } from '../../../components/ui/input';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '../../../components/ui/table';
import {
  useGetIndustriesQuery,
  useCreateIndustryMutation,
  useUpdateIndustryMutation,
  useDeleteIndustryMutation,
} from '../../../store/api/industryApi';
import { validateIndustry } from '../../../utils/industriesValidation';
import {
  IndustryDeleteModal,
  IndustryConfigureModal,
  IndustryAddModal,
} from './IndustryModals';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from '../../../components/ui/dialog';

const normalizeRole = (r) => String(r || '').trim().toLowerCase();
const pageDarkStyle = { backgroundColor: '#15161A' };

const SuperadminIndustriesPage = () => {
  const { user } = useAuth();

  // API hooks
  const { data: industriesData, isLoading: industriesLoading, error: industriesError } = useGetIndustriesQuery();
  const [createIndustry, { isLoading: isCreating }] = useCreateIndustryMutation();
  const [updateIndustry, { isLoading: isUpdating }] = useUpdateIndustryMutation();
  const [deleteIndustry, { isLoading: isDeleting }] = useDeleteIndustryMutation();

  const isSuperadmin = useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => normalizeRole(r) === 'superadmin');
  }, [user]);

  const [expandedAbout, setExpandedAbout] = useState(null); // The industry object being viewed
  const [error, setError] = useState('');
  const [companies, setCompanies] = useState([]);
  const [companiesLoading, setCompaniesLoading] = useState(false);
  // Fetch companies to show association
  const fetchCompanies = async () => {
    try {
      setCompaniesLoading(true);
      const data = await authenticatedFetchJson(`${API_BASE_URL}/superadmin/companies`);
      setCompanies(Array.isArray(data) ? data : []);
    } catch (err) {
      console.error('Failed to fetch companies:', err);
    } finally {
      setCompaniesLoading(false);
    }
  };

  React.useEffect(() => {
    if (isSuperadmin) {
      fetchCompanies();
    }
  }, [isSuperadmin]);

  const [addModal, setAddModal] = useState({
    open: false,
    code: '',
    name: '',
    description: '',
    files: [],
  });
  const [search, setSearch] = useState('');
  const [confirmDelete, setConfirmDelete] = useState({
    open: false,
    industry: null,
  });
  const [configureModal, setConfigureModal] = useState({
    open: false,
    industry: null,
    code: '',
    name: '',
    description: '',
    is_active: true,
    newFiles: [],
    existingFiles: [],
    removedExistingFileIds: [],
  });
  const [configureValidationErrors, setConfigureValidationErrors] = useState({});

  // Use API data or empty array
  const industries = industriesData?.data || industriesData || [];

  const filteredIndustries = useMemo(() => {
    const term = search.trim().toLowerCase();
    if (!term) return industries;
    return industries.filter((i) => {
      const code = String(i.code || '').toLowerCase();
      const name = String(i.name || '').toLowerCase();
      return code.includes(term) || name.includes(term);
    });
  }, [industries, search]);

  const handleCreateIndustry = async () => {
    setError('');
    
    const code = addModal.code.trim().toUpperCase();
    const name = addModal.name.trim();
    const description = addModal.description.trim();

    if (!code || !name) {
       setError('Code and Industry Name are required');
       return;
    }

    // Check for duplicate code
    const duplicateCode = industries.some((i) => String(i.code).toLowerCase() === code.toLowerCase());
    if (duplicateCode) {
      setError('Industry code already exists');
      return;
    }

    try {
      const formData = new FormData();
      formData.append('code', code.toUpperCase()); // Send as UPPERCASE as requested 
      formData.append('name', name);
      formData.append('description', description);
      
      addModal.files.forEach((f) => {
        formData.append('files', f);
      });

      await createIndustry(formData).unwrap();

      setAddModal({ 
        open: false, 
        code: '', 
        name: '', 
        description: '', 
        files: [] 
      });

      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_SUCCESS',
            data: {
              message: 'Industry created successfully!',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
    } catch (err) {
      console.error('Failed to create industry:', err);
      setError(err?.data?.message || 'Failed to create industry. Please try again.');
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_ERROR',
            data: {
              message: 'Failed to create industry. Please try again.',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
    }
  };

  const openDeleteConfirm = (industry) => {
    if (!industry?.id) return;
    setConfirmDelete({ open: true, industry });
  };

  const closeDeleteConfirm = () => {
    setConfirmDelete({ open: false, industry: null });
  };

  const handleConfirmDeleteIndustry = async () => {
    const industry = confirmDelete.industry;
    if (!industry?.id) return;

    try {
      await deleteIndustry(industry.id).unwrap();
      closeDeleteConfirm();

      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_SUCCESS',
            data: {
              message: 'Industry deleted successfully!',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
    } catch (err) {
      console.error('Failed to delete industry:', err);
      setError(err?.data?.message || 'Failed to delete industry. Please try again.');
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_ERROR',
            data: {
              message: 'Failed to delete industry. Please try again.',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
    }
  };

  const openConfigure = (industry) => {
    if (!industry?.id) return;
    setConfigureModal({
      open: true,
      industry,
      code: industry.code || '',
      name: industry.name || '',
      description: industry.description || '',
      is_active: !!industry.is_active,
      newFiles: [],
      existingFiles: industry.files || industry.knowledge_files || [], // Match backend files key
      removedExistingFileIds: [],
    });
    setConfigureValidationErrors({});
  };

  const closeConfigure = () => {
    setConfigureModal({ 
      open: false, 
      industry: null, 
      code: '', 
      name: '', 
      description: '',
      is_active: true,
      newFiles: [],
      existingFiles: [],
      removedExistingFileIds: [],
    });
    setConfigureValidationErrors({});
  };

  const handleSaveConfigure = async () => {
    const industry = configureModal.industry;
    if (!industry?.id) return;

    const code = configureModal.code.trim().toUpperCase();
    const name = configureModal.name.trim();
    const description = configureModal.description.trim();
    const newFiles = configureModal.newFiles || [];

    // Validate using Yup schema - only validate new files
    const { valid, errors } = await validateIndustry({
      code,
      name,
      description,
      files: newFiles.map(f => ({ file: f, name: f.name })),
    });

    if (!valid) {
      setConfigureValidationErrors(errors);
      return;
    }

    // Check for duplicate code
    const duplicateCode = industries.some(
      (i) => i.id !== industry.id && String(i.code).toLowerCase() === code.toLowerCase(),
    );

    if (duplicateCode) {
      setConfigureValidationErrors({ code: 'Industry code already exists' });
      return;
    }

    try {
      const formData = new FormData();
      formData.append('code', code.toUpperCase()); // Send as UPPERCASE as requested
      formData.append('name', name);
      formData.append('description', configureModal.description);
      formData.append('is_active', configureModal.is_active ? 'true' : 'false');

      // Add new files
      newFiles.forEach((f) => {
        formData.append('files', f);
      });

      await updateIndustry({
        id: industry.id,
        formData: formData,
      }).unwrap();

      setError('');
      setConfigureValidationErrors({});
      closeConfigure();

      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: {
            type: 'GENERIC_SUCCESS',
            data: {
              message: 'Industry updated successfully!',
              timestamp: new Date().toISOString(),
            },
          },
        }));
      }
    } catch (err) {
      console.error('Failed to update industry:', err);
      // Show API error in modal validation errors
      const errorMessage = err?.data?.message || 'Failed to update industry. Please try again.';
      setConfigureValidationErrors({ submit: errorMessage });
    }
  };

  if (!isSuperadmin) {
    return (
      <div className="dark-theme-purple min-h-screen p-6" style={pageDarkStyle}>
        <div className="max-w-3xl">
          <div className="flex items-center gap-2 mb-4">
            <Shield className="w-5 h-5 text-gray-700" />
            <h1 className="text-xl font-semibold text-[#8f1cf7]">Industry Page</h1>
          </div>
          <Card>
            <CardContent className="pt-6">
              <p className="text-sm text-gray-700">
                You don&apos;t have access to manage industries. This page is visible only to users with the
                <span className="font-semibold"> superadmin</span> role.
              </p>
            </CardContent>
          </Card>
        </div>
      </div>
    );
  }

  return (
    <div className="dark-theme-purple min-h-screen p-6" style={pageDarkStyle}>
      <div className="max-w-6xl mx-auto space-y-6">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <FolderTree className="w-5 h-5 text-gray-700" />
            <div>
              <h1 className="text-xl font-semibold text-[#8f1cf7]">Industry Page</h1>
              <p className="text-sm text-gray-600">Manage industries (superadmin only).</p>
            </div>
          </div>
          <Button onClick={() => setAddModal({ ...addModal, open: true })} className="!bg-[#8f1cf7] hover:!bg-[#7a15d4] text-white">
            <Plus className="w-4 h-4 mr-2" />
            Create Industry
          </Button>
        </div>

        {error && (
          <div className="bg-red-50 border border-red-200 text-red-700 text-sm rounded-md px-4 py-3">
            <p className="font-semibold mb-1">{error}</p>
          </div>
        )}

        {industriesError && (
          <div className="bg-red-50 border border-red-200 text-red-700 text-sm rounded-md px-4 py-3">
            Failed to load industries. Please try again.
          </div>
        )}

        <Card className="bg-[#25262A] border-[#383838] text-[#E5E7EB]">
          <CardHeader>
            <div className="flex flex-col sm:flex-row sm:items-center gap-3">
              <CardTitle className="text-lg text-[#8f1cf7]">All Industries</CardTitle>
              <Input
                type="text"
                placeholder="Search by code or name..."
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                className="w-56 h-10 bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF]/50 focus-visible:ring-offset-0 focus:ring-offset-[#15161A] transition-colors"
              />
              <span className="text-sm text-[#9ca3af] whitespace-nowrap font-medium ml-auto">
                {filteredIndustries.length} {filteredIndustries.length === 1 ? 'industry' : 'industries'}
              </span>
            </div>
          </CardHeader>
          <CardContent className="p-0">
            {industriesLoading ? (
              <div className="p-8 text-center">
                <div className="inline-flex items-center gap-2 text-gray-600">
                  <div className="animate-spin rounded-full h-4 w-4 border-b-2 border-blue-600"></div>
                  <span className="text-sm font-medium">Loading industries...</span>
                </div>
              </div>
            ) : (
              <div className="overflow-x-auto">
                <Table className="bg-[#25262A]">
                  <TableHeader className="[&_tr]:border-b-0">
                    <TableRow className="bg-[#1f2024] border-0 hover:bg-[#1f2024]">
                      <TableHead className="font-semibold pl-6 text-[#E5E7EB]">Name</TableHead>
                      <TableHead className="font-semibold text-[#E5E7EB]">Code</TableHead>
                      <TableHead className="font-semibold text-[#E5E7EB]">Status</TableHead>
                      <TableHead className="py-4 text-[12px] font-bold text-[#E5E7EB] uppercase tracking-wider">About</TableHead>
                      <TableHead className="py-4 text-[12px] font-bold text-[#E5E7EB] uppercase tracking-wider">Companies</TableHead>
                      <TableHead className="font-semibold text-[#E5E7EB]">Docs</TableHead>
                      <TableHead className="font-semibold text-[#E5E7EB]">Updated at</TableHead>
                      <TableHead className="text-right font-semibold pr-6 text-[#E5E7EB]">Actions</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {filteredIndustries.map((i) => (
                      <TableRow key={i.id} className="border-[#383838] hover:!bg-[#2d2f34] transition-colors">
                        <TableCell className="text-[#E5E7EB] font-medium pl-6">{i.name}</TableCell>
                        <TableCell className="text-[#9ca3af] font-mono text-xs">{i.code}</TableCell>
                        <TableCell>
                          <span className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium ${
                            i.is_active 
                              ? 'bg-emerald-500/15 text-emerald-300' 
                              : 'bg-[#2c2d31] text-[#9ca3af]'
                          }`}>
                            {i.is_active ? 'Active' : 'Inactive'}
                          </span>
                        </TableCell>
                        <TableCell className="py-5">
                          <div className="max-w-[200px]">
                            {i.description ? (
                              <div 
                                className="text-[13px] text-[#9ca3af] cursor-pointer group"
                                onClick={() => setExpandedAbout(i)}
                              >
                                <div className="line-clamp-1 hover:text-[#8f1cf7] transition-colors relative">
                                  {i.description}
                                  <span className="text-[#8f1cf7] font-bold ml-0.5">..</span>
                                </div>
                              </div>
                            ) : (
                              <span className="text-[12px] text-[#71717a] italic">No description</span>
                            )}
                          </div>
                        </TableCell>
                        <TableCell className="py-5">
                          <div className="max-w-[150px] truncate">
                            {(() => {
                              const associatedCompanies = companies.filter(c => c.industry_name === i.name);
                              if (associatedCompanies.length === 0) return <span className="text-[#71717a] italic text-[12px]">None</span>;
                              return (
                                <span className="text-[13px] text-[#9ca3af] font-medium" title={associatedCompanies.map(c => c.name).join(', ')}>
                                  {associatedCompanies.map(c => c.name).join(', ')}
                                </span>
                              );
                            })()}
                          </div>
                        </TableCell>
                        <TableCell className="text-[#9ca3af]">
                          <span className="inline-flex items-center gap-1.5 px-2 py-0.5 bg-[#2c2d31] text-[#9ca3af] rounded-md text-xs font-medium border border-[#3a3a42]">
                            <FileText className="w-3 h-3 text-[#71717a]" />
                            {Array.isArray(i.files) ? i.files.length : 0}
                          </span>
                        </TableCell>
                        <TableCell className="text-[#9ca3af] text-sm">
                          {i.updated_at ? new Date(i.updated_at).toLocaleString() : '—'}
                        </TableCell>
                        <TableCell className="text-right pr-6">
                          <div className="flex items-center justify-end gap-2">
                            <Button
                              variant="outline"
                              onClick={() => openConfigure(i)}
                              disabled={isUpdating || isDeleting}
                              className="inline-flex items-center gap-1 px-3 py-1.5 h-auto text-xs font-medium text-[#9ca3af] border border-[#383838] rounded-md !bg-transparent hover:!bg-[#2d2f34] hover:text-[#E5E7EB] transition-colors"
                            >
                              <Settings className="w-4 h-4 mr-1" />
                              Edit
                            </Button>
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => openDeleteConfirm(i)}
                              disabled={isUpdating || isDeleting}
                              className="text-red-600 hover:text-red-700 hover:bg-red-50"
                            >
                              <Trash2 className="w-4 h-4" />
                            </Button>
                          </div>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
                {filteredIndustries.length === 0 && (
                  <div className="p-8 text-center">
                    <p className="text-[#9ca3af] font-medium">No industries found.</p>
                    <p className="text-sm text-[#71717a] mt-1">Try adjusting your search filters</p>
                  </div>
                )}
              </div>
            )}
          </CardContent>
        </Card>

        <IndustryDeleteModal
          open={confirmDelete.open}
          industry={confirmDelete.industry}
          onClose={closeDeleteConfirm}
          onConfirm={handleConfirmDeleteIndustry}
          isLoading={isDeleting}
        />

        <IndustryConfigureModal
          open={configureModal.open}
          configureModal={configureModal}
          onClose={closeConfigure}
          onSave={handleSaveConfigure}
          isLoading={isUpdating}
          validationErrors={configureValidationErrors}
          onCodeChange={(value) =>
            setConfigureModal((prev) => ({
              ...prev,
              code: value.toUpperCase(),
            }))
          }
          onNameChange={(value) =>
            setConfigureModal((prev) => ({
              ...prev,
              name: value,
            }))
          }
          onDescriptionChange={(value) =>
            setConfigureModal((prev) => ({
              ...prev,
              description: value,
            }))
          }
          onFilesChange={(file) =>
            setConfigureModal((prev) => ({
              ...prev,
              newFiles: [...(prev.newFiles || []), file],
            }))
          }
          onRemoveFile={(index) =>
            setConfigureModal((prev) => ({
              ...prev,
              newFiles: (prev.newFiles || []).filter((_, i) => i !== index),
            }))
          }
          onRemoveExistingFile={(fileId) =>
            setConfigureModal((prev) => ({
              ...prev,
              removedExistingFileIds: [...(prev.removedExistingFileIds || []), fileId],
              existingFiles: (prev.existingFiles || []).filter((f) => f.id !== fileId),
            }))
          }
          onStatusChange={(value) =>
            setConfigureModal((prev) => ({
              ...prev,
              is_active: value === 'active' ? 1 : 0,
            }))
          }
        />

        <IndustryAddModal
          open={addModal.open}
          onClose={() => setAddModal({ open: false, code: '', name: '', description: '', files: [] })}
          onSave={handleCreateIndustry}
          addModal={addModal}
          onNameChange={(val) => setAddModal({ ...addModal, name: val })}
          onCodeChange={(val) => setAddModal({ ...addModal, code: val })}
          onDescriptionChange={(val) => setAddModal({ ...addModal, description: val })}
          onFilesChange={(newFiles) => setAddModal({ ...addModal, files: [...addModal.files, ...newFiles] })}
          onRemoveFile={(idx) => setAddModal({ ...addModal, files: addModal.files.filter((_, i) => i !== idx) })}
          isLoading={isCreating}
          error={error}
        />
        {/* About Details Modal */}
        <Dialog open={!!expandedAbout} onOpenChange={() => setExpandedAbout(null)}>
          <DialogContent className="sm:max-w-[500px] bg-[#25262A] border-[#383838] text-[#E5E7EB]">
             <DialogHeader>
               <DialogTitle className="flex items-center gap-2 text-[#E5E7EB]">
                 <div className="w-8 h-8 rounded bg-[#8f1cf7]/10 flex items-center justify-center">
                    <FileText className="w-4 h-4 text-[#8f1cf7]" />
                 </div>
                 About {expandedAbout?.name}
               </DialogTitle>
             </DialogHeader>
             <div className="py-4">
               <p className="text-[14px] text-[#9ca3af] leading-relaxed whitespace-pre-wrap">
                 {expandedAbout?.description}
               </p>
             </div>
             <div className="flex justify-end">
               <Button onClick={() => setExpandedAbout(null)} className="!bg-[#8f1cf7] hover:!bg-[#7a15d4] text-white">
                 Close
               </Button>
             </div>
          </DialogContent>
        </Dialog>
      </div>
    </div>
  );
};

export default SuperadminIndustriesPage;