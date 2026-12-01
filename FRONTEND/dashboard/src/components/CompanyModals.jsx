import React, { useEffect, useMemo, useState } from 'react';
import { X, Save, Plus, Trash2, Upload, Globe, MapPin, CreditCard, Building2, Info, FileText, Sparkles, Search, Check, ChevronsUpDown, Download } from 'lucide-react';
import { API_BASE_URL } from '../config/api';
import { authenticatedFetch, authenticatedFetchJson } from '../utils/authenticatedFetch';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from './ui/dialog';
import { Input } from './ui/input';
import { Button } from './ui/button';
import { Textarea } from './ui/textarea';
import {
  SelectValue,
} from './ui/select';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from './ui/popover';
import { cn } from '../lib/utils';

const SearchableSelect = ({ value, onValueChange, options, placeholder, emptyMessage = "No options found" }) => {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");

  const filteredOptions = useMemo(() => {
    if (!search) return options;
    return options.filter(opt => 
      opt.label.toLowerCase().includes(search.toLowerCase())
    );
  }, [options, search]);

  const selectedLabel = useMemo(() => {
    return options.find(opt => opt.value === value)?.label || "";
  }, [options, value]);

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          variant="outline"
          role="combobox"
          aria-expanded={open}
          className="w-full h-10 justify-between font-normal bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] hover:bg-[#2d2f34] hover:text-[#E5E7EB]"
        >
          <span className="truncate">
             {selectedLabel || placeholder}
          </span>
          <ChevronsUpDown className="ml-2 h-4 w-4 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-[var(--radix-popover-trigger-width)] p-0 z-[100] bg-[#25262A] border-[#383838] shadow-xl rounded-xl text-[#E5E7EB]">
        <div className="flex items-center border-b border-[#383838] px-3 h-10 shrink-0">
          <Search className="mr-2 h-3.5 w-3.5 shrink-0 text-[#71717a]" />
          <input
            className="flex h-full w-full bg-transparent py-3 text-[13px] text-[#E5E7EB] outline-none placeholder:text-[#71717a] disabled:cursor-not-allowed disabled:opacity-50"
            placeholder={`Search ${placeholder.toLowerCase()}...`}
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        </div>
        <div className="max-h-[220px] overflow-y-auto p-1 scrollbar-hide">
          {filteredOptions.length === 0 ? (
            <p className="py-6 text-center text-[12px] text-[#71717a] italic">{emptyMessage}</p>
          ) : (
            filteredOptions.map((opt) => (
              <button
                key={opt.value}
                onClick={() => {
                  onValueChange(opt.value);
                  setOpen(false);
                  setSearch("");
                }}
                className={cn(
                  "relative flex w-full cursor-pointer select-none items-center rounded-lg px-3 py-2 text-[13px] outline-none transition-colors hover:bg-[#8f1cf7]/5 hover:text-[#8f1cf7]",
                  value === opt.value ? "bg-[#8f1cf7]/5 text-[#8f1cf7] font-semibold" : "text-[#9ca3af]"
                )}
              >
                <div className="flex-1 truncate">{opt.label}</div>
                {value === opt.value && (
                  <Check className="ml-2 h-3.5 w-3.5 shrink-0" />
                )}
              </button>
            ))
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
};

const resolveIndustryFromCompany = (company) =>
  company?.industry_name ||
  company?.industryName ||
  company?.industry?.name ||
  (typeof company?.industry === 'string' ? company.industry : '') ||
  '';

const Preview = ({ alt, src }) => {
  if (!src) {
    return (
      <div className="w-14 h-14 rounded-lg border border-dashed border-[#3a3a42] bg-[#1f2024] flex items-center justify-center shrink-0 shadow-inner">
        <Upload className="w-4 h-4 text-[#71717a]" />
      </div>
    );
  }
  return (
    <a href={src} target="_blank" rel="noreferrer" className="inline-flex shrink-0">
      <img
        src={src}
        alt={alt}
        className="w-14 h-14 rounded-lg border border-[#3a3a42] object-cover bg-[#1f2024] shadow-sm ring-1 ring-[#383838]"
      />
    </a>
  );
};

const KnowledgeFilesModal = ({ open, onClose, files = [] }) => {
  return (
    <Dialog open={open} onOpenChange={(v) => !v && onClose()}>
      <DialogContent className="bg-[#25262A] border border-[#383838] text-white max-w-md w-full rounded-xl shadow-2xl p-0 overflow-hidden">
        <DialogHeader className="px-5 pt-5 pb-3 border-b border-[#383838]">
          <DialogTitle className="text-[14px] font-semibold text-[#E5E7EB]">Knowledge Files <span className="text-[#71717a] font-normal">({files.length})</span></DialogTitle>
        </DialogHeader>

        <div className="px-4 py-3">
          <div className="max-h-[380px] overflow-y-auto space-y-1 pr-1">
            {files.map((f, idx) => (
              <div key={idx} className="flex items-center gap-2 p-2 px-3 rounded-lg bg-[#1f2024] border border-[#383838] hover:border-[#4a4a52] transition-colors group min-w-0">
                <FileText className="w-3.5 h-3.5 text-[#71717a] shrink-0" />
                <span className="text-[11px] text-[#9ca3af] font-medium flex-1 min-w-0 break-all leading-snug">{f.file_name}</span>
                <div className="flex items-center gap-1.5 shrink-0 ml-2">
                  <span className="text-[9px] text-[#71717a] font-mono">Live</span>
                  {f.file_url && (
                    <a
                      href={f.file_url}
                      target="_blank"
                      rel="noreferrer"
                      title="Download"
                      className="text-[#71717a] hover:text-[#8f1cf7] transition-colors opacity-0 group-hover:opacity-100"
                    >
                      <Download className="w-3.5 h-3.5" />
                    </a>
                  )}
                </div>
              </div>
            ))}
          </div>
        </div>

        <div className="px-5 py-3 border-t border-[#383838] flex justify-end bg-[#1f2024]">
          <Button variant="ghost" onClick={onClose} className="hover:bg-[#2d2f34] text-[#9ca3af] hover:text-[#E5E7EB] font-medium h-8 px-5 text-[12px]">
            Close
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
};

export const CompanyEditModal = ({ open, company, industryOptions = [], subscriptionOptions = [], onClose, onSaved }) => {
  const companyCode = company?.code || '';
  const [loadingConfig, setLoadingConfig] = useState(false);
  const [isGeneratingAI, setIsGeneratingAI] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [form, setForm] = useState({
    name: '',
    industryName: '',
    address: '',
    website: '',
    plan: '',
    about: '',
  });
  const [files, setFiles] = useState({
    logo: null,
    avatar: null,
    ogImage: null,
    favicon: null,
    knowledgeFiles: [],
  });
  const [existing, setExisting] = useState({
    logoUrl: '',
    avatarUrl: '',
    ogImageUrl: '',
    faviconUrl: '',
    knowledgeFiles: [],
  });

  const [preview, setPreview] = useState({ logo: '', avatar: '', ogImage: '', favicon: '' });
  const [showKnowledgeModal, setShowKnowledgeModal] = useState(false);

  useEffect(() => {
    let logoUrl = '';
    let avatarUrl = '';
    let ogImageUrl = '';
    let faviconUrl = '';
    if (files.logo) {
      logoUrl = URL.createObjectURL(files.logo);
    }
    if (files.avatar) {
      avatarUrl = URL.createObjectURL(files.avatar);
    }
    if (files.ogImage) {
      ogImageUrl = URL.createObjectURL(files.ogImage);
    }
    if (files.favicon) {
      faviconUrl = URL.createObjectURL(files.favicon);
    }
    setPreview({ logo: logoUrl, avatar: avatarUrl, ogImage: ogImageUrl, favicon: faviconUrl });
    return () => {
      if (logoUrl) URL.revokeObjectURL(logoUrl);
      if (avatarUrl) URL.revokeObjectURL(avatarUrl);
      if (ogImageUrl) URL.revokeObjectURL(ogImageUrl);
      if (faviconUrl) URL.revokeObjectURL(faviconUrl);
    };
  }, [files.logo, files.avatar, files.ogImage, files.favicon]);

  useEffect(() => {
    if (!open || !companyCode) return;

    const fetchCompanyConfig = async () => {
      setLoadingConfig(true);
      setError('');
      try {
        const config = await authenticatedFetchJson(
          `${API_BASE_URL}/superadmin/companies/${encodeURIComponent(companyCode)}/config`,
          { method: 'GET' }
        );

        setForm({
          name: config?.name || company?.name || '',
          industryName: config?.industry_name || resolveIndustryFromCompany(company),
          address: config?.address || '',
          website: config?.website || '',
          plan:
            config?.subscription_tier_key ||
            config?.plan_key ||
            config?.plan ||
            company?.plan ||
            company?.subscription?.key ||
            company?.subscription?.id ||
            '',
          about: config?.about_company || config?.about || company?.about || company?.description || '',
        });
        setExisting({
          logoUrl: config?.logo_url || company?.logo_url || '',
          avatarUrl: config?.avatar_url || company?.avatar_url || '',
          ogImageUrl: config?.og_image_url || company?.og_image_url || '',
          faviconUrl: config?.favicon_url || company?.favicon_url || '',
          knowledgeFiles: config?.config_files || config?.files || config?.knowledge_files || [],
        });
        setFiles({ logo: null, avatar: null, ogImage: null, favicon: null, knowledgeFiles: [] });
      } catch (e) {
        setForm({
          name: company?.name || '',
          industryName: resolveIndustryFromCompany(company),
          address: company?.address || '',
          website: company?.website || '',
          plan: company?.plan || company?.subscription?.key || company?.subscription?.id || '',
          about: company?.about || company?.description || '',
        });
        setExisting({
          logoUrl: company?.logo_url || '',
          avatarUrl: company?.avatar_url || '',
          ogImageUrl: company?.og_image_url || '',
          faviconUrl: company?.favicon_url || '',
          knowledgeFiles: company?.files || company?.knowledge_files || [],
        });
        setFiles({ logo: null, avatar: null, ogImage: null, favicon: null, knowledgeFiles: [] });
        setError(e?.message || 'Failed to load company config');
      } finally {
        setLoadingConfig(false);
      }
    };

    fetchCompanyConfig();
  }, [open, companyCode, company]);

  const handleSave = async (e) => {
    if (e) e.preventDefault();
    if (!companyCode) return;
    setSaving(true);
    setError('');
    try {
      const body = new FormData();
      body.set('name', form.name);
      body.set('industry_name', form.industryName);
      body.set('address', form.address);
      body.set('website', form.website);
      body.set('plan_key', form.plan);
      body.set('subscription_tier_key', form.plan);
      body.set('about_company', form.about);
      body.set('technical_prompt', form.about);
      
      if (files.logo) body.set('logo', files.logo);
      if (files.avatar) body.set('avatar', files.avatar);
      if (files.ogImage) body.set('og_image', files.ogImage);
      if (files.favicon) body.set('favicon', files.favicon);
      (files.knowledgeFiles || []).forEach((file) => body.append('config_files', file));

      const res = await authenticatedFetch(`${API_BASE_URL}/superadmin/companies/${encodeURIComponent(companyCode)}/config`, {
        method: 'PUT',
        body,
      });
      if (!res.ok) throw new Error(`HTTP error! status: ${res.status}`);
      
      onSaved?.();
      onClose?.();
    } catch (e) {
      setError(e?.message || 'Failed to save company');
    } finally {
      setSaving(false);
    }
  };

  const fillWithAI = async () => {
    if (!form.name?.trim()) return;

    try {
      setIsGeneratingAI(true);
      const response = await authenticatedFetchJson(
        `${API_BASE_URL}/superadmin/companies/ai-text-generation`,
        {
          method: 'POST',
          body: JSON.stringify({
            name: form.name?.trim() || '',
            company_name: form.name?.trim() || '',
            industry_name: form.industryName || '',
            website: form.website || '',
            address: form.address || '',
            about_company: form.about || '',
            plan_key: form.plan || '',
            subscription_tier_key: form.plan || '',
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

      setForm((prev) => ({ ...prev, about: generatedText }));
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

  if (!open) return null;

  return (
    <Dialog open={open} onOpenChange={onClose}>
      <DialogContent className="!max-w-[750px] !p-0 overflow-hidden flex flex-col !h-[80vh] gap-0 bg-[#25262A] border-[#383838] text-[#E5E7EB]">
        <DialogHeader className="shrink-0 px-6 py-4 border-b border-[#383838] flex flex-row items-center justify-between bg-[#25262A] z-10">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-lg bg-[#8f1cf7]/10 flex items-center justify-center">
              <Building2 className="w-5 h-5 text-[#8f1cf7]" />
            </div>
            <div>
              <DialogTitle className="text-lg font-semibold text-[#E5E7EB] line-clamp-1">Edit company</DialogTitle>
              <div className="text-[11px] text-[#9ca3af] font-medium mt-0.5 tracking-tight uppercase">{form.name || 'Company Profile'}</div>
            </div>
          </div>
          <button onClick={onClose} className="p-2 rounded-md hover:bg-[#2d2f34] text-[#9ca3af] transition-colors">
            <X className="w-5 h-5" />
          </button>
        </DialogHeader>

        <div className="flex-1 overflow-y-auto px-1">
          <div className="px-5 py-6 space-y-8">
            {error && (
              <div className="bg-red-900/20 border border-red-800/40 rounded-lg p-4 text-sm text-red-400 animate-in fade-in slide-in-from-top-1 mx-5">
                {error}
              </div>
            )}

            <div className="space-y-6">
              <div className="px-5 grid grid-cols-2 gap-x-6 gap-y-5">
                <div className="space-y-1.5 col-span-2 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Company Name <span className="text-red-500">*</span></label>
                  <Input
                    value={form.name}
                    disabled={loadingConfig}
                    onChange={(e) => setForm({ ...form, name: e.target.value })}
                    placeholder="e.g. ACME Corp"
                    className="h-10 bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
                  />
                </div>

                <div className="space-y-1.5 col-span-2 md:col-span-1 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Industry</label>
                  <SearchableSelect 
                    value={form.industryName}
                    onValueChange={(val) => setForm({ ...form, industryName: val })}
                    options={industryOptions}
                    placeholder="Select industry"
                    emptyMessage="No industries found"
                  />
                </div>

                <div className="space-y-1.5 col-span-2 md:col-span-1 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Plan</label>
                  <SearchableSelect 
                    value={form.plan}
                    onValueChange={(val) => setForm({ ...form, plan: val })}
                    options={subscriptionOptions}
                    placeholder="Select plan"
                    emptyMessage="No plans found"
                  />
                </div>

                <div className="space-y-1.5 col-span-2 md:col-span-1 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Website</label>
                  <div className="relative">
                    <Input
                      value={form.website}
                      disabled={loadingConfig}
                      onChange={(e) => setForm({ ...form, website: e.target.value })}
                      placeholder="https://example.com"
                      className="h-10 bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
                    />
                  </div>
                </div>

                <div className="space-y-1.5 col-span-2 md:col-span-1 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Address</label>
                  <div className="relative">
                    <Input
                      value={form.address}
                      disabled={loadingConfig}
                      onChange={(e) => setForm({ ...form, address: e.target.value })}
                      placeholder="Street, City, Country"
                      className="h-10 bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
                    />
                  </div>
                </div>

                <div className="space-y-1.5 col-span-2 text-left pt-2">
                  <div className="flex items-center justify-between font-semibold">
                    <label className="text-[13px] text-[#9ca3af]">About Company</label>
                    {form.name && (
                      <button 
                        type="button" 
                        onClick={fillWithAI}
                        disabled={loadingConfig || isGeneratingAI}
                        className="text-[10px] font-bold text-[#8f1cf7] hover:text-[#7a15d4] flex items-center gap-1 uppercase tracking-wider group transition-all animate-in fade-in zoom-in-95 duration-200"
                      >
                        <Sparkles className="w-3 h-3 group-hover:scale-110 transition-transform" />
                        {isGeneratingAI ? 'Generating AI text...' : 'Fill with AI'}
                      </button>
                    )}
                  </div>
                  <Textarea
                    value={form.about}
                    disabled={loadingConfig}
                    onChange={(e) => setForm({ ...form, about: e.target.value })}
                    placeholder="Tell us about the company's core mission..."
                    className="min-h-[180px] resize-y bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
                    rows={8}
                  />
                </div>
              </div>
            </div>

            <div className="px-5 grid grid-cols-2 gap-x-6 gap-y-4 pt-2">
               <div className="space-y-3 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Company Logo</label>
                  <div className="flex items-center gap-3">
                     <Preview alt="Logo preview" src={preview.logo || existing.logoUrl} />
                    <label className="cursor-pointer flex-1 flex flex-col items-center justify-center h-14 border border-dashed border-[#3a3a42] rounded-lg hover:bg-[#2d2f34] transition-all group overflow-hidden">
                        <div className="flex items-center">
                        <Upload className="w-4 h-4 text-[#71717a] group-hover:text-[#8f1cf7] mr-2" />
                        <p className="text-[11px] text-[#71717a] font-bold group-hover:text-[#9ca3af]">UPDATE LOGO</p>
                        </div>
                        <input type="file" disabled={loadingConfig} className="hidden" accept="image/*" onChange={(e) => setFiles({ ...files, logo: e.target.files?.[0] || null })} />
                     </label>
                  </div>
               </div>

               <div className="space-y-3 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Avatar</label>
                  <div className="flex items-center gap-3">
                     <Preview alt="Avatar preview" src={preview.avatar || existing.avatarUrl} />
                    <label className="cursor-pointer flex-1 flex flex-col items-center justify-center h-14 border border-dashed border-[#3a3a42] rounded-lg hover:bg-[#2d2f34] transition-all group overflow-hidden">
                        <div className="flex items-center">
                        <Upload className="w-4 h-4 text-[#71717a] group-hover:text-[#8f1cf7] mr-2" />
                        <p className="text-[11px] text-[#71717a] font-bold group-hover:text-[#9ca3af]">UPDATE AVATAR</p>
                        </div>
                        <input type="file" disabled={loadingConfig} className="hidden" accept="image/*" onChange={(e) => setFiles({ ...files, avatar: e.target.files?.[0] || null })} />
                     </label>
                  </div>
               </div>

               <div className="space-y-3 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">OG Image</label>
                  <div className="flex items-center gap-3">
                     <Preview alt="OG image preview" src={preview.ogImage || existing.ogImageUrl} />
                    <label className="cursor-pointer flex-1 flex flex-col items-center justify-center h-14 border border-dashed border-[#3a3a42] rounded-lg hover:bg-[#2d2f34] transition-all group overflow-hidden">
                        <div className="flex items-center">
                        <Upload className="w-4 h-4 text-[#71717a] group-hover:text-[#8f1cf7] mr-2" />
                        <p className="text-[11px] text-[#71717a] font-bold group-hover:text-[#9ca3af]">UPDATE OG IMAGE</p>
                        </div>
                        <input type="file" disabled={loadingConfig} className="hidden" accept="image/*" onChange={(e) => setFiles({ ...files, ogImage: e.target.files?.[0] || null })} />
                     </label>
                  </div>
               </div>

               <div className="space-y-3 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Favicon</label>
                  <div className="flex items-center gap-3">
                     <Preview alt="Favicon preview" src={preview.favicon || existing.faviconUrl} />
                    <label className="cursor-pointer flex-1 flex flex-col items-center justify-center h-14 border border-dashed border-[#3a3a42] rounded-lg hover:bg-[#2d2f34] transition-all group overflow-hidden">
                        <div className="flex items-center">
                        <Upload className="w-4 h-4 text-[#71717a] group-hover:text-[#8f1cf7] mr-2" />
                        <p className="text-[11px] text-[#71717a] font-bold group-hover:text-[#9ca3af]">UPDATE FAVICON</p>
                        </div>
                        <input type="file" disabled={loadingConfig} className="hidden" accept="image/*" onChange={(e) => setFiles({ ...files, favicon: e.target.files?.[0] || null })} />
                     </label>
                  </div>
               </div>

               <div className="space-y-3 text-left">
                  <div className="flex items-center justify-between">
                    <label className="text-[13px] font-semibold text-[#9ca3af]">Upload Knowledge</label>
                    {existing.knowledgeFiles.length > 0 && (
                      <button
                        type="button"
                        onClick={() => setShowKnowledgeModal(true)}
                        className="text-[10px] text-[#8f1cf7] hover:text-[#a855f7] font-semibold transition-colors"
                      >
                        Show Full ({existing.knowledgeFiles.length})
                      </button>
                    )}
                  </div>
                  <div className="space-y-2">
                    <label className="cursor-pointer flex flex-col items-center justify-center w-full h-14 border border-dashed border-[#3a3a42] rounded-lg hover:bg-[#2d2f34] transition-all group overflow-hidden">
                       <div className="flex items-center">
                        <Plus className="w-4 h-4 text-[#71717a] group-hover:text-[#8f1cf7] mr-2" />
                        <p className="text-[11px] text-[#71717a] font-bold group-hover:text-[#9ca3af]">ADD KNOWLEDGE</p>
                       </div>
                       <input type="file" disabled={loadingConfig} multiple className="hidden" onChange={(e) => setFiles({ ...files, knowledgeFiles: [...files.knowledgeFiles, ...Array.from(e.target.files || [])] })} />
                    </label>
                    <div className="max-h-[80px] overflow-y-auto space-y-1 pr-1">
                      {existing.knowledgeFiles.map((f, idx) => (
                        <div key={idx} className="flex items-center justify-between p-1.5 px-2 bg-[#1f2024] rounded-lg border border-[#383838] group shadow-sm">
                          <span className="text-[10px] text-[#9ca3af] font-medium truncate flex-1 pr-2">{f.file_name}</span>
                          <div className="flex items-center gap-1.5 shrink-0">
                            <span className="text-[9px] text-[#71717a] font-mono">Live</span>
                            {f.file_url && (
                              <a
                                href={f.file_url}
                                target="_blank"
                                rel="noreferrer"
                                title="Download"
                                className="text-[#71717a] hover:text-[#8f1cf7] transition-colors"
                                onClick={(e) => e.stopPropagation()}
                              >
                                <Download className="w-3 h-3" />
                              </a>
                            )}
                          </div>
                        </div>
                      ))}
                      {files.knowledgeFiles.map((f, idx) => (
                        <div key={`new-${idx}`} className="flex items-center justify-between p-1.5 px-2 bg-[#8f1cf7]/5 rounded-lg border border-[#8f1cf7]/10 group shadow-sm">
                          <span className="text-[10px] text-[#8f1cf7] font-bold truncate flex-1 pr-2">{f.name}</span>
                          <button onClick={() => setFiles({ ...files, knowledgeFiles: files.knowledgeFiles.filter((_, i) => i !== idx) })} className="text-[#71717a] hover:text-red-500 transition-colors">
                            <X className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      ))}
                    </div>
                  </div>
               </div>

               <KnowledgeFilesModal
                 open={showKnowledgeModal}
                 onClose={() => setShowKnowledgeModal(false)}
                 files={existing.knowledgeFiles}
               />
            </div>
          </div>
        </div>

        <div className="shrink-0 px-8 py-6 border-t border-[#383838] flex flex-row items-center justify-end gap-3 bg-[#25262A] z-10 sticky bottom-0">
          <Button variant="ghost" onClick={onClose} disabled={saving || loadingConfig} className="hover:bg-[#2d2f34] text-[#9ca3af] hover:text-[#E5E7EB] font-medium h-10 px-6">
            Cancel
          </Button>
          <Button
            onClick={handleSave}
            disabled={saving || loadingConfig}
            className="bg-[#8f1cf7] hover:bg-[#7a15d4] text-white min-w-[140px] h-10 rounded-lg shadow-sm font-semibold transition-all"
          >
            {loadingConfig ? 'Loading config...' : saving ? 'Synchronizing...' : 'Save Updates'}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
};

export const CompanyAddModal = ({
  open,
  addModal,
  onClose,
  onSave,
  onCodeChange,
  onNameChange,
  onIndustryNameChange,
  onAddressChange,
  onWebsiteChange,
  onPlanChange,
  onAboutChange,
  onLogoChange,
  onFilesChange,
  onRemoveFile,
  industryOptions = [],
  subscriptionOptions = [],
  isLoading,
  error,
}) => {
  const [isGeneratingAI, setIsGeneratingAI] = useState(false);

  const fillWithAI = async () => {
    const companyName = (addModal.name || '').trim();
    if (!companyName) return;

    try {
      setIsGeneratingAI(true);
      const response = await authenticatedFetchJson(
        `${API_BASE_URL}/superadmin/companies/ai-text-generation`,
        {
          method: 'POST',
          body: JSON.stringify({
            name: companyName,
            company_name: companyName,
            industry_name: addModal.industryName || '',
            website: addModal.website || '',
            address: addModal.address || '',
            about_company: addModal.about || '',
            plan_key: addModal.plan || '',
            subscription_tier_key: addModal.plan || '',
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

      onAboutChange(generatedText);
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

  if (!open) return null;

  return (
    <Dialog open={open} onOpenChange={onClose}>
      <DialogContent className="!max-w-[750px] !p-0 overflow-hidden flex flex-col !h-[80vh] gap-0 bg-[#25262A] border-[#383838] text-[#E5E7EB]">
        <DialogHeader className="shrink-0 px-6 py-4 border-b border-[#383838] flex flex-row items-center justify-between bg-[#25262A] z-10">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-lg bg-[#8f1cf7]/10 flex items-center justify-center">
              <Plus className="w-5 h-5 text-[#8f1cf7]" />
            </div>
            <div>
              <DialogTitle className="text-lg font-semibold text-[#E5E7EB]">Add company</DialogTitle>
            </div>
          </div>
          <button onClick={onClose} className="p-2 rounded-md hover:bg-[#2d2f34] text-[#9ca3af]">
            <X className="w-5 h-5" />
          </button>
        </DialogHeader>

        <div className="flex-1 overflow-y-auto px-1">
          <div className="px-5 py-6 space-y-8">
            {error && (
              <div className="bg-red-900/20 border border-red-800/40 rounded-lg p-4 text-sm text-red-400 animate-in fade-in slide-in-from-top-1 mx-5">
                {error}
              </div>
            )}

            <div className="space-y-6">
              <div className="px-5 grid grid-cols-2 gap-x-6 gap-y-5">
                <div className="space-y-1.5 col-span-2 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Company Name <span className="text-red-500">*</span></label>
                  <Input
                    value={addModal.name}
                    onChange={(e) => onNameChange(e.target.value)}
                    placeholder="e.g. ACME Corp"
                    className="h-10 bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
                    required
                  />
                </div>

                <div className="space-y-1.5 col-span-2 md:col-span-1 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Industry</label>
                  <SearchableSelect 
                    value={addModal.industryName}
                    onValueChange={onIndustryNameChange}
                    options={industryOptions}
                    placeholder="Select industry"
                  />
                </div>

                <div className="space-y-1.5 col-span-2 md:col-span-1 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Plan</label>
                  <SearchableSelect 
                    value={addModal.plan}
                    onValueChange={onPlanChange}
                    options={subscriptionOptions}
                    placeholder="Select plan"
                  />
                </div>

                <div className="space-y-1.5 col-span-2 md:col-span-1 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Website</label>
                  <div className="relative">
                    <Input
                      value={addModal.website}
                      onChange={(e) => onWebsiteChange(e.target.value)}
                      placeholder="https://example.com"
                      className="h-10 bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
                    />
                  </div>
                </div>

                <div className="space-y-1.5 col-span-2 md:col-span-1 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Address</label>
                  <div className="relative">
                    <Input
                      value={addModal.address}
                      onChange={(e) => onAddressChange(e.target.value)}
                      placeholder="Street address"
                      className="h-10 bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
                    />
                  </div>
                </div>

                <div className="space-y-1.5 col-span-2 text-left pt-2">
                   <div className="flex items-center justify-between font-semibold">
                    <label className="text-[13px] text-[#9ca3af]">About Company</label>
                    {addModal.name && (
                      <button 
                        type="button" 
                        onClick={fillWithAI}
                        disabled={isLoading || isGeneratingAI}
                        className="text-[10px] font-bold text-[#8f1cf7] hover:text-[#7a15d4] flex items-center gap-1 uppercase tracking-wider group transition-all animate-in fade-in zoom-in-95 duration-200"
                      >
                        <Sparkles className="w-3 h-3 group-hover:scale-110 transition-transform" />
                        {isGeneratingAI ? 'Generating AI text...' : 'Fill with AI'}
                      </button>
                    )}
                  </div>
                  <Textarea
                    value={addModal.about}
                    onChange={(e) => onAboutChange(e.target.value)}
                    placeholder="Short description of the company..."
                    className="min-h-[180px] resize-y bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus:border-[#8E51FF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8E51FF] focus-visible:ring-offset-0"
                    rows={8}
                  />
                </div>
              </div>
            </div>

            <div className="px-5 grid grid-cols-2 gap-x-6 pt-2">
               <div className="space-y-3 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Company Logo</label>
                  <div className="flex items-center gap-3">
                     <Preview alt="Logo preview" src={addModal.logo ? URL.createObjectURL(addModal.logo) : ''} />
                    <label className="cursor-pointer flex-1 flex flex-col items-center justify-center h-14 border border-dashed border-[#3a3a42] rounded-lg hover:bg-[#2d2f34] transition-all group overflow-hidden">
                        <div className="flex items-center">
                        <Upload className="w-4 h-4 text-[#71717a] group-hover:text-[#8f1cf7] mr-2" />
                        <p className="text-[11px] text-[#71717a] font-bold group-hover:text-[#9ca3af]">UPLOAD LOGO</p>
                        </div>
                        <input type="file" className="hidden" accept="image/*" onChange={(e) => onLogoChange(e.target.files?.[0] || null)} />
                     </label>
                  </div>
               </div>

               <div className="space-y-3 text-left">
                  <label className="text-[13px] font-semibold text-[#9ca3af]">Upload Knowledge</label>
                  <div className="space-y-2">
                    <label className="cursor-pointer flex flex-col items-center justify-center w-full h-14 border border-dashed border-[#3a3a42] rounded-lg hover:bg-[#2d2f34] transition-all group overflow-hidden">
                       <div className="flex items-center">
                        <Plus className="w-4 h-4 text-[#71717a] group-hover:text-[#8f1cf7] mr-2" />
                        <p className="text-[11px] text-[#71717a] font-bold group-hover:text-[#9ca3af]">ADD KNOWLEDGE</p>
                       </div>
                       <input type="file" multiple className="hidden" onChange={(e) => Array.from(e.target.files || []).forEach(f => onFilesChange(f))} />
                    </label>
                    
                    <div className="max-h-[80px] overflow-y-auto space-y-1 pr-1">
                       {addModal.knowledgeFiles.map((f, idx) => (
                            <div key={idx} className="flex items-center justify-between p-1.5 px-2 bg-[#1f2024] rounded-lg border border-[#383838] group shadow-sm">
                              <span className="text-[10px] text-[#9ca3af] font-medium truncate flex-1 pr-2">{f.name}</span>
                              <button onClick={(e) => { e.preventDefault(); e.stopPropagation(); onRemoveFile(idx); }} className="text-[#71717a] hover:text-red-500">
                               <X className="w-3.5 h-3.5" />
                           </button>
                          </div>
                       ))}
                    </div>
                  </div>
               </div>
            </div>
          </div>
        </div>

        <div className="shrink-0 px-8 py-6 border-t border-[#383838] flex flex-row items-center justify-end gap-3 bg-[#25262A] z-10 sticky bottom-0">
          <Button variant="ghost" onClick={onClose} disabled={isLoading} className="hover:bg-[#2d2f34] text-[#9ca3af] hover:text-[#E5E7EB] font-medium h-10 px-6">
            Cancel
          </Button>
          <Button
            onClick={(e) => { e.preventDefault(); onSave(e); }}
            disabled={isLoading}
            className="bg-[#8f1cf7] hover:bg-[#7a15d4] text-white min-w-[140px] h-10 rounded-lg shadow-sm font-semibold transition-all"
          >
            {isLoading ? 'Creating...' : 'Add company'}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
};
