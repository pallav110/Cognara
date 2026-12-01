import React, { useMemo, useState } from 'react';
import { CreditCard, Shield, Trash2, Plus, Settings, Search } from 'lucide-react';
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
  useGetSubscriptionsQuery,
  useCreateSubscriptionMutation,
  useUpdateSubscriptionMutation,
  useDeleteSubscriptionMutation,
} from '../../../store/api/subscriptionApi';
import { SubscriptionModals, SubscriptionDeleteModal } from './SubscriptionModals';

const normalizeRole = (r) => String(r || '').trim().toLowerCase();

const SuperadminSubscriptionPage = () => {
  const { user } = useAuth();

  // API hooks
  const { data: subscriptionsData, isLoading: loading, error: fetchError } = useGetSubscriptionsQuery();
  const [createSubscription, { isLoading: isCreating }] = useCreateSubscriptionMutation();
  const [updateSubscription, { isLoading: isUpdating }] = useUpdateSubscriptionMutation();
  const [deleteSubscription, { isLoading: isDeleting }] = useDeleteSubscriptionMutation();

  const isSuperadmin = useMemo(() => {
    const roles = user?.roles;
    if (!Array.isArray(roles)) return false;
    return roles.some((r) => normalizeRole(r) === 'superadmin');
  }, [user]);

  const [search, setSearch] = useState('');
  const [modalState, setModalState] = useState({
    open: false,
    mode: 'add', // 'add' or 'edit'
    data: {
      key: '',
      label: '',
      monthly_price: '',
      description: '',
      features: [],
      is_active: true,
    },
  });

  const [deleteModal, setDeleteModal] = useState({
    open: false,
    subscription: null,
  });

  const subscriptions = useMemo(() => {
    return Array.isArray(subscriptionsData?.data) ? subscriptionsData.data : (Array.isArray(subscriptionsData) ? subscriptionsData : []);
  }, [subscriptionsData]);

  const filteredSubscriptions = useMemo(() => {
    const term = search.trim().toLowerCase();
    if (!term) return subscriptions;
    return subscriptions.filter((s) => {
      const name = String(s.name || '').toLowerCase();
      const code = String(s.code || '').toLowerCase();
      return name.includes(term) || code.includes(term);
    });
  }, [subscriptions, search]);

  const handleOpenAdd = () => {
    setModalState({
      open: true,
      mode: 'add',
      data: {
        key: '',
        label: '',
        monthly_price: '',
        description: '',
        features: [],
        is_active: true,
      },
    });
  };

  const handleOpenEdit = (sub) => {
    setModalState({
      open: true,
      mode: 'edit',
      data: {
        key: sub.key || '',
        label: sub.label || '',
        monthly_price: sub.monthly_price || '',
        description: sub.description || '',
        features: Array.isArray(sub.features) ? sub.features : [],
        is_active: sub.is_active !== false,
      },
    });
  };

  const handleCloseModal = () => {
    setModalState((prev) => ({ ...prev, open: false }));
  };

  const handleSave = async (formData) => {
    try {
      if (modalState.mode === 'add') {
        await createSubscription(formData).unwrap();
      } else {
        await updateSubscription({ id: modalState.data.key, subscription: formData }).unwrap();
      }
      handleCloseModal();
      
      // Dispatch success notification
      window.dispatchEvent(new CustomEvent('alertNotification', {
        detail: {
          type: 'GENERIC_SUCCESS',
          data: {
            message: `Subscription tier ${modalState.mode === 'add' ? 'created' : 'updated'} successfully!`,
            timestamp: new Date().toISOString(),
          },
        },
      }));
    } catch (err) {
      console.error('Failed to save subscription:', err);
      // Let the modal handle error display
      throw err;
    }
  };

  const handleOpenDelete = (sub) => {
    setDeleteModal({ open: true, subscription: sub });
  };

  const handleDelete = async () => {
    if (!deleteModal.subscription?.key) return;
    try {
      await deleteSubscription(deleteModal.subscription.key).unwrap();
      setDeleteModal({ open: false, subscription: null });
      
      window.dispatchEvent(new CustomEvent('alertNotification', {
        detail: {
          type: 'GENERIC_SUCCESS',
          data: {
            message: 'Subscription tier deleted successfully!',
            timestamp: new Date().toISOString(),
          },
        },
      }));
    } catch (err) {
      console.error('Failed to delete subscription:', err);
    }
  };

  if (!isSuperadmin) {
    return (
      <div className="dark-theme-purple min-h-screen p-6" style={{ backgroundColor: '#15161A' }}>
        <div className="max-w-3xl">
          <div className="flex items-center gap-2 mb-4">
            <Shield className="w-5 h-5 text-[#9ca3af]" />
            <h1 className="text-xl font-semibold text-[#8f1cf7]">Subscription Tiers</h1>
          </div>
          <Card className="bg-[#25262A] border-[#383838] text-[#E5E7EB]">
            <CardContent className="pt-6">
              <p className="text-sm text-[#9ca3af]">
                You don&apos;t have access to manage subscription tiers. This page is visible only to users with the
                <span className="font-semibold"> superadmin</span> role.
              </p>
            </CardContent>
          </Card>
        </div>
      </div>
    );
  }

  return (
    <div className="dark-theme-purple min-h-screen p-6" style={{ backgroundColor: '#15161A' }}>
      <div className="max-w-6xl mx-auto space-y-6">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <CreditCard className="w-5 h-5 text-[#9ca3af]" />
            <div>
              <h1 className="text-xl font-semibold text-[#8f1cf7]">Subscription Tiers</h1>
              <p className="text-sm text-[#9ca3af]">Manage pricing plans and subscription limits.</p>
            </div>
          </div>
          <Button
            onClick={handleOpenAdd}
            className="!bg-[#8f1cf7] hover:!bg-[#7a15d4] whitespace-nowrap text-white"
          >
            <Plus className="w-4 h-4 mr-2" />
            Add Tier
          </Button>
        </div>

        <Card className="bg-[#25262A] border-[#383838] text-[#E5E7EB]">
          <CardHeader>
            <div className="flex flex-col sm:flex-row sm:items-center gap-3">
              <CardTitle className="text-lg text-[#8f1cf7]">Tiers List</CardTitle>
              <div className="relative w-72 h-9 ml-auto">
                <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-400" />
                <Input
                  type="text"
                  placeholder="Search tiers..."
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  className="pl-9 h-full bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a]"
                />
              </div>
              <span className="text-sm text-[#9ca3af] whitespace-nowrap font-medium">
                {filteredSubscriptions.length} {filteredSubscriptions.length === 1 ? 'tier' : 'tiers'}
              </span>
            </div>
          </CardHeader>
          <CardContent className="p-0">
            {loading ? (
              <div className="p-8 text-center">
                <div className="inline-flex items-center gap-2 text-[#9ca3af]">
                  <div className="animate-spin rounded-full h-4 w-4 border-b-2 border-[#8E51FF]"></div>
                  <span className="text-sm font-medium">Loading tiers...</span>
                </div>
              </div>
            ) : (
              <div className="overflow-x-auto">
                <Table className="bg-[#25262A]">
                  <TableHeader className="[&_tr]:border-b-0">
                    <TableRow className="bg-[#1f2024] border-0 hover:bg-[#1f2024]">
                      <TableHead className="font-semibold pl-6 text-[#E5E7EB]">Key</TableHead>
                      <TableHead className="font-semibold text-[#E5E7EB]">Label</TableHead>
                      <TableHead className="font-semibold text-[#E5E7EB]">Monthly Price</TableHead>
                      <TableHead className="font-semibold text-right pr-6 text-[#E5E7EB]">Actions</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {filteredSubscriptions.map((s) => (
                      <TableRow key={s.key} className="border-[#383838] hover:!bg-[#2d2f34] transition-colors">
                        <TableCell className="text-[#E5E7EB] font-medium pl-6 font-mono text-xs uppercase">{s.key}</TableCell>
                        <TableCell className="text-[#9ca3af]">{s.label}</TableCell>
                        <TableCell className="text-[#E5E7EB] font-medium">
                          {s.monthly_price ? `$${s.monthly_price}` : '—'}
                        </TableCell>
                        <TableCell className="text-right pr-6">
                          <div className="flex items-center justify-end gap-2">
                            <Button
                              variant="outline"
                              size="sm"
                              onClick={() => handleOpenEdit(s)}
                              disabled={isUpdating || isDeleting}
                              className="border-[#383838] text-[#9ca3af] !bg-transparent hover:!bg-[#2d2f34] hover:text-[#E5E7EB]"
                            >
                              <Settings className="w-4 h-4 mr-1" />
                              Edit
                            </Button>
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => handleOpenDelete(s)}
                              disabled={isUpdating || isDeleting}
                              className="text-red-600 hover:text-red-700 hover:bg-red-50"
                            >
                              <Trash2 className="w-4 h-4" />
                            </Button>
                          </div>
                        </TableCell>
                      </TableRow>
                    ))}
                    {filteredSubscriptions.length === 0 && (
                      <TableRow>
                        <TableCell colSpan={5} className="p-8 text-center">
                          <p className="text-[#71717a] font-medium">No subscription tiers found.</p>
                        </TableCell>
                      </TableRow>
                    )}
                  </TableBody>
                </Table>
              </div>
            )}
          </CardContent>
        </Card>

        {modalState.open && (
           <SubscriptionModals
             mode={modalState.mode}
             data={modalState.data}
             onClose={handleCloseModal}
             onSave={handleSave}
             isLoading={isCreating || isUpdating}
           />
        )}

        {deleteModal.open && (
           <SubscriptionDeleteModal
             open={deleteModal.open}
             subscription={deleteModal.subscription}
             onClose={() => setDeleteModal({ open: false, subscription: null })}
             onConfirm={handleDelete}
             isLoading={isDeleting}
           />
        )}
      </div>
    </div>
  );
};

export default SuperadminSubscriptionPage;
