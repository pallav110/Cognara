import React, { useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Building2, Shield, Trash2, Plus, Settings } from 'lucide-react';
import { useAuth } from '../contexts/AuthContext';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetch, authenticatedFetchJson } from '../utils/authenticatedFetch';
import { CompanyEditModal, CompanyAddModal } from './CompanyModals';
import { useGetIndustriesQuery } from '../store/api/industryApi';
import { useGetSubscriptionsQuery } from '../store/api/subscriptionApi';

const normalizeRole = (r) => String(r || '').trim().toLowerCase();

const SuperadminCompaniesPage = () => {
  const { user } = useAuth();
  const navigate = useNavigate();

  const isSuperadmin = useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => normalizeRole(r) === 'superadmin');
  }, [user]);

  const [companies, setCompanies] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [creating, setCreating] = useState(false);
  const [addModalOpen, setAddModalOpen] = useState(false);
  const [deletingCodes, setDeletingCodes] = useState(new Set());
  const [newCompany, setNewCompany] = useState({
    code: '',
    name: '',
    industryName: '',
    address: '',
    website: '',
    plan: '',
    about: '',
    logo: null,
    knowledgeFiles: [],
  });

  const [confirmDelete, setConfirmDelete] = useState({
    open: false,
    company: null,
  });

  const [search, setSearch] = useState('');

  const [configureModal, setConfigureModal] = useState({
    open: false,
    company: null,
  });
  const { data: industriesData } = useGetIndustriesQuery();
  const industryOptions = useMemo(() => {
    const industries = industriesData?.data || industriesData || [];
    if (!Array.isArray(industries)) return [];
    return industries
      .map((i) => ({ label: String(i?.name || i?.label || '').trim(), value: String(i?.name || i?.label || '').trim() }))
      .filter(i => i.label)
      .sort((a, b) => a.label.localeCompare(b.label));
  }, [industriesData]);

  const { data: subscriptionsData } = useGetSubscriptionsQuery();
  const subscriptionOptions = useMemo(() => {
    const subs = subscriptionsData?.data || subscriptionsData || [];
    if (!Array.isArray(subs)) return [];
    return subs
      .map((s) => ({ label: String(s?.label || s?.name || '').trim(), value: String(s?.key || s?.id || '').trim() }))
      .filter(s => s.label)
      .sort((a, b) => a.label.localeCompare(b.label));
  }, [subscriptionsData]);

  const fetchCompanies = async () => {
    try {
      setLoading(true);
      setError('');
      const basePath =
        search.trim().length > 0
          ? `${API_BASE_URL}/superadmin/companies/search`
          : `${API_BASE_URL}/superadmin/companies`;

      const url =
        search.trim().length > 0
          ? `${basePath}?q=${encodeURIComponent(search.trim())}`
          : basePath;

      const data = await authenticatedFetchJson(url, { method: 'GET' });
      setCompanies(Array.isArray(data) ? data : []);
    } catch (err) {
      console.error('Failed to load companies:', err);
      setError(err.message || 'Failed to load companies');
      setCompanies([]);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (!isSuperadmin) {
      setLoading(false);
      return;
    }
    const t = setTimeout(() => {
      fetchCompanies();
    }, 300);
    return () => clearTimeout(t);
  }, [isSuperadmin, search]);

  const handleCreateCompany = async (e) => {
    e.preventDefault();
    if (!newCompany.name.trim()) {
      setError('Company name is required');
      return;
    }

    try {
      setCreating(true);
      setError('');
      const formData = new FormData();
      // Auto-generate code from name if not provided (now that field is removed)
      const generatedCode = newCompany.code.trim() || newCompany.name.trim().replace(/\s+/g, '').toUpperCase().substring(0, 10);
      formData.append('code', generatedCode);
      formData.append('name', newCompany.name.trim());
      formData.append('industry_name', newCompany.industryName || '');
      formData.append('address', newCompany.address || '');
      formData.append('website', newCompany.website || '');
      formData.append('plan', newCompany.plan || '');
      formData.append('about_company', newCompany.about || '');
      
      if (newCompany.logo) {
        formData.append('logo', newCompany.logo);
      }
      
      if (newCompany.knowledgeFiles && newCompany.knowledgeFiles.length > 0) {
        newCompany.knowledgeFiles.forEach((f) => {
          formData.append('knowledge_files', f);
        });
      }

      await authenticatedFetchJson(`${API_BASE_URL}/superadmin/companies`, {
        method: 'POST',
        body: formData, // FormData automatically handles multipart
      });

      setNewCompany({ 
        code: '', 
        name: '', 
        industryName: '', 
        address: '', 
        website: '', 
        plan: '', 
        about: '', 
        logo: null, 
        knowledgeFiles: [] 
      });
      setAddModalOpen(false);
      fetchCompanies();
    } catch (err) {
      console.error('Failed to create company:', err);
      if (String(err.message || '').includes('400')) {
        setError('Company code already exists or is invalid');
      } else {
        setError(err.message || 'Failed to create company');
      }
    } finally {
      setCreating(false);
    }
  };

  const openDeleteConfirm = (company) => {
    if (!company?.code) return;
    setConfirmDelete({
      open: true,
      company,
    });
  };

  const closeDeleteConfirm = () => {
    setConfirmDelete({
      open: false,
      company: null,
    });
  };

  const handleConfirmDeleteCompany = async () => {
    const company = confirmDelete.company;
    if (!company?.code) return;

    try {
      setDeletingCodes((prev) => new Set(prev).add(company.code));
      await authenticatedFetch(
        `${API_BASE_URL}/superadmin/companies/${encodeURIComponent(
          company.code,
        )}?deactivate_members=true`,
        {
          method: 'DELETE',
        },
      );
      closeDeleteConfirm();
      fetchCompanies();
    } catch (err) {
      console.error('Failed to delete company:', err);
      if (String(err.message || '').includes('404')) {
        setError('Company not found or already deleted');
      } else {
        setError(err.message || 'Failed to delete company');
      }
    } finally {
      setDeletingCodes((prev) => {
        const next = new Set(prev);
        next.delete(company.code);
        return next;
      });
    }
  };

  const handleViewMembers = (company) => {
    if (!company?.code) return;
    navigate(`/superadmin/companies/${encodeURIComponent(company.code)}/members`);
  };

  const openConfigure = (company) => {
    if (!company?.code) return;
    setConfigureModal({ open: true, company });
  };

  const closeConfigure = () => {
    setConfigureModal({ open: false, company: null });
  };

  if (!isSuperadmin) {
    return (
      <div className="dark-theme-purple min-h-screen p-6" style={{ backgroundColor: '#15161A' }}>
        <div className="max-w-3xl">
          <div className="flex items-center gap-2 mb-2">
            <Shield className="w-5 h-5 text-gray-700" />
            <h1 className="text-xl font-semibold text-[#8f1cf7]">Companies</h1>
          </div>
          <div className="bg-white border border-gray-200 rounded-lg p-5">
            <p className="text-sm text-gray-700">
              You don&apos;t have access to manage companies. This page is visible only to users with the
              <span className="font-semibold"> superadmin</span> role.
            </p>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="dark-theme-purple min-h-screen p-6" style={{ backgroundColor: '#15161A' }}>
      <div className="max-w-6xl mx-auto space-y-6">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Building2 className="w-5 h-5 text-gray-700" />
            <div>
              <h1 className="text-xl font-semibold text-[#8f1cf7]">Companies</h1>
              <p className="text-sm text-gray-600">
                Manage companies and their members (superadmin only).
              </p>
            </div>
          </div>
          <button
            onClick={() => { setAddModalOpen(true); setError(''); }}
            className="inline-flex items-center gap-2 px-4 py-2 text-sm font-medium text-white !bg-[#8f1cf7] rounded-md hover:!bg-[#7a15d4] transition"
          >
            <Plus className="w-4 h-4" />
            Add Company
          </button>
        </div>

        {error && !addModalOpen && (
          <div className="bg-red-50 border border-red-200 text-red-700 text-sm rounded-md px-4 py-3">
            {error}
          </div>
        )}

        <div className="bg-[#25262A] border border-[#383838] rounded-lg overflow-hidden">
          <div className="px-5 py-4 border-b border-[#383838] flex flex-wrap items-center gap-3">
            <h2 className="text-sm font-semibold text-[#E5E7EB]">All companies</h2>
            <input
              type="text"
              placeholder="Search by code or name..."
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              className="flex-1 min-w-[200px] max-w-sm border border-[#3a3a42] rounded-md px-3 py-1.5 text-sm bg-[#1f2024] text-[#E5E7EB] placeholder:text-[#71717a]"
            />
            <span className="text-sm text-[#9ca3af] ml-auto">
              {companies.length} compan{companies.length === 1 ? 'y' : 'ies'}
            </span>
          </div>

          {loading ? (
            <div className="px-5 py-6 text-sm text-[#9ca3af]">Loading companies...</div>
          ) : (
            <div className="overflow-x-auto">
              <table className="min-w-full text-sm">
                <thead className="bg-[#1f2024] text-[#9ca3af] border-0">
                  <tr className="border-0">
                    <th className="text-left font-medium px-5 py-3">Code</th>
                    <th className="text-left font-medium px-5 py-3">Name</th>
                    <th className="text-left font-medium px-5 py-3">Members</th>
                    <th className="text-left font-medium px-5 py-3">Created at</th>
                    <th className="text-right font-medium px-5 py-3">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#383838]">
                  {companies.map((c) => (
                    <tr key={c.id || c.code} className="hover:bg-[#2d2f34]">
                      <td className="px-5 py-3 text-[#E5E7EB]">{c.code}</td>
                      <td className="px-5 py-3 text-[#9ca3af]">{c.name}</td>
                      <td className="px-5 py-3 text-[#9ca3af]">{c.member_count ?? 0}</td>
                      <td className="px-5 py-3 text-[#9ca3af]">
                        {c.created_at ? new Date(c.created_at).toLocaleString() : '—'}
                      </td>
                      <td className="px-5 py-3 text-right">
                        <div className="flex items-center justify-end gap-2">
                          <button
                            type="button"
                            onClick={() => handleViewMembers(c)}
                            className="px-3 py-1.5 text-xs font-medium text-[#8f1cf7] border border-[#8f1cf7] rounded-md hover:bg-[#8f1cf7]/10 transition-colors"
                          >
                            View members
                          </button>
                          <button
                            type="button"
                            onClick={() => openConfigure(c)}
                            className="inline-flex items-center gap-1 px-3 py-1.5 text-xs font-medium text-[#9ca3af] border border-[#383838] rounded-md hover:bg-[#2d2f34] transition-colors"
                          >
                            <Settings className="w-4 h-4" />
                            Edit
                          </button>
                          <button
                            type="button"
                            onClick={() => openDeleteConfirm(c)}
                            disabled={deletingCodes.has(c.code)}
                            className="p-1.5 text-red-600 hover:bg-red-50 rounded-md disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                            title="Delete company and deactivate members"
                          >
                            <Trash2 className="w-4 h-4" />
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                  {!loading && companies.length === 0 && (
                    <tr>
                      <td className="px-5 py-6 text-[#71717a]" colSpan={5}>
                        No companies found.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          )}
        </div>

        {confirmDelete.open && confirmDelete.company && (
          <div className="fixed inset-0 z-50 flex items-center justify-center bg-black bg-opacity-40">
            <div className="bg-white rounded-lg shadow-xl w-full max-w-md">
              <div className="px-5 py-4 border-b border-gray-200">
                <h2 className="text-base font-semibold text-gray-900">Delete company</h2>
              </div>
              <div className="px-5 py-4 space-y-2">
                <p className="text-sm text-gray-700">
                  Are you sure you want to delete this company? All its members will be deactivated
                  before deletion.
                </p>
                <p className="text-sm text-gray-500">
                  <span className="font-medium">{confirmDelete.company.name}</span> (
                  {confirmDelete.company.code})
                </p>
              </div>
              <div className="px-5 py-4 border-t border-gray-200 flex items-center justify-end gap-3">
                <button
                  type="button"
                  onClick={closeDeleteConfirm}
                  className="px-4 py-2 text-sm font-medium text-gray-700 bg-white border border-gray-300 rounded-md hover:bg-gray-50 transition-colors"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={handleConfirmDeleteCompany}
                  className="px-4 py-2 text-sm font-medium text-white bg-red-600 rounded-md hover:bg-red-700 transition-colors"
                >
                  Delete
                </button>
              </div>
            </div>
          </div>
        )}

        <CompanyEditModal
          open={configureModal.open}
          company={configureModal.company}
          industryOptions={industryOptions}
          subscriptionOptions={subscriptionOptions}
          onClose={() => setConfigureModal({ open: false, company: null })}
          onSaved={fetchCompanies}
        />

        <CompanyAddModal
          open={addModalOpen}
          onClose={() => {
            setAddModalOpen(false);
            setNewCompany({
              code: '',
              name: '',
              industryName: '',
              address: '',
              website: '',
              plan: '',
              about: '',
              logo: null,
              knowledgeFiles: [],
            });
            setError('');
          }}
          onSave={handleCreateCompany}
          addModal={newCompany}
          onCodeChange={(val) => setNewCompany({ ...newCompany, code: val })}
          onNameChange={(val) => setNewCompany({ ...newCompany, name: val })}
          onIndustryNameChange={(val) => setNewCompany({ ...newCompany, industryName: val })}
          onAddressChange={(val) => setNewCompany({ ...newCompany, address: val })}
          onWebsiteChange={(val) => setNewCompany({ ...newCompany, website: val })}
          onPlanChange={(val) => setNewCompany({ ...newCompany, plan: val })}
          onAboutChange={(val) => setNewCompany({ ...newCompany, about: val })}
          onLogoChange={(val) => setNewCompany({ ...newCompany, logo: val })}
          onFilesChange={(newFile) => setNewCompany({ ...newCompany, knowledgeFiles: [...newCompany.knowledgeFiles, newFile] })}
          onRemoveFile={(idx) => setNewCompany({ ...newCompany, knowledgeFiles: newCompany.knowledgeFiles.filter((_, i) => i !== idx) })}
          industryOptions={industryOptions}
          subscriptionOptions={subscriptionOptions}
          isLoading={creating}
          error={error}
        />
      </div>
    </div>
  );
};

export default SuperadminCompaniesPage;

