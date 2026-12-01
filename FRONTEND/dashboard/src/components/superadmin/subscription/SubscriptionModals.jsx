import React, { useState, useEffect } from 'react';
import { CreditCard, X, Plus, Trash2 } from 'lucide-react';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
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

export const SubscriptionDeleteModal = ({ open, subscription, onClose, onConfirm, isLoading }) => {
  if (!open || !subscription) return null;

  return (
    <AlertDialog open={open} onOpenChange={onClose}>
      <AlertDialogContent className="bg-[#25262A] border border-[#383838] text-[#E5E7EB]">
        <AlertDialogHeader>
          <AlertDialogTitle className="text-[#E5E7EB]">Delete Subscription Tier</AlertDialogTitle>
          <AlertDialogDescription className="text-[#9ca3af]">
            Are you sure you want to delete this subscription tier? This action cannot be undone.
            <div className="mt-2 font-medium text-[#E5E7EB] font-mono uppercase">
              {subscription.label} ({subscription.key})
            </div>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <div className="flex gap-3 justify-end mt-4">
          <AlertDialogCancel disabled={isLoading} className="!bg-[#2c2d31] !border-[#383838] !text-[#E5E7EB] hover:!bg-[#2d2f34] hover:!text-[#E5E7EB] mt-0">Cancel</AlertDialogCancel>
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

export const SubscriptionModals = ({ mode, data, onClose, onSave, isLoading }) => {
  const [formData, setFormData] = useState({
    key: '',
    label: '',
    monthly_price: '',
    description: '',
    features: [],
  });

  const [newFeature, setNewFeature] = useState('');
  const [errors, setErrors] = useState({});

  useEffect(() => {
    if (data) {
      setFormData({
        key: data.key || '',
        label: data.label || '',
        monthly_price: data.monthly_price || '',
        description: data.description || '',
        features: Array.isArray(data.features) ? [...data.features] : [],
      });
    }
  }, [data]);

  const validate = () => {
    const newErrors = {};
    if (!formData.label.trim()) newErrors.label = 'Label is required';
    if (!formData.key.trim()) newErrors.key = 'Key (code) is required';
    if (!formData.monthly_price.toString().trim()) newErrors.monthly_price = 'Price is required';
    
    setErrors(newErrors);
    return Object.keys(newErrors).length === 0;
  };

  const handleAddFeature = () => {
    if (!newFeature.trim()) return;
    setFormData(prev => ({
      ...prev,
      features: [...prev.features, newFeature.trim()]
    }));
    setNewFeature('');
  };

  const handleRemoveFeature = (index) => {
    setFormData(prev => ({
      ...prev,
      features: prev.features.filter((_, i) => i !== index)
    }));
  };

  const handleSubmit = async () => {
    if (!validate()) return;
    
    try {
      await onSave({
        ...formData,
        key: formData.key.toLowerCase().trim(),
        monthly_price: parseFloat(formData.monthly_price) || 0,
      });
    } catch (err) {
      const msg = err?.data?.message || 'Something went wrong';
      setErrors({ submit: msg });
    }
  };

  return (
    <Dialog open={true} onOpenChange={onClose}>
      <DialogContent className="sm:max-w-[600px] !max-w-[600px] p-0 gap-0 overflow-hidden !max-h-[95vh] overflow-y-auto bg-[#25262A] border-[#383838] text-[#E5E7EB]">
        <DialogHeader className="px-6 py-4 border-b border-[#383838] flex flex-row items-center justify-between space-y-0 sticky top-0 bg-[#25262A] z-10">
          <div>
            <DialogTitle className="text-lg font-semibold flex items-center gap-2">
              <CreditCard className="w-5 h-5 text-[#8f1cf7]" />
              {mode === 'add' ? 'Add New Tier' : 'Edit Subscription Tier'}
            </DialogTitle>
          </div>
          <button
            onClick={onClose}
            className="p-1 rounded-md hover:bg-[#2d2f34] transition-colors text-[#9ca3af]"
          >
            <X className="w-5 h-5" />
          </button>
        </DialogHeader>

        <div className="px-6 py-6 pb-8 space-y-6">
          {errors.submit && (
            <div className="bg-red-900/20 border border-red-800/40 rounded-md p-3 text-sm text-red-400">
              {errors.submit}
            </div>
          )}

          <div className="grid grid-cols-2 gap-4">
            <div className="space-y-1.5">
              <label className="text-[13px] font-semibold text-[#9ca3af] flex items-center gap-1.5">
                Label <span className="text-red-500">*</span>
              </label>
              <Input
                value={formData.label}
                onChange={(e) => setFormData({ ...formData, label: e.target.value })}
                placeholder="e.g. Starter"
                className={`h-11 bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus-visible:ring-[#8f1cf7] ${errors.label ? 'border-red-500' : ''}`}
                disabled={isLoading}
              />
              {errors.label && <p className="text-[11px] text-red-500 ml-1">{errors.label}</p>}
            </div>

            <div className="space-y-1.5">
              <label className="text-[13px] font-semibold text-[#9ca3af] flex items-center gap-1.5">
                Key (code) <span className="text-red-500">*</span>
              </label>
              <Input
                value={formData.key}
                onChange={(e) => setFormData({ ...formData, key: e.target.value })}
                placeholder="e.g. starter"
                className={`h-11 bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus-visible:ring-[#8f1cf7] ${errors.key ? 'border-red-500' : ''}`}
                disabled={isLoading}
              />
              {errors.key && <p className="text-[11px] text-red-500 ml-1">{errors.key}</p>}
            </div>
          </div>

          <div className="space-y-1.5">
            <label className="text-[13px] font-semibold text-[#9ca3af] flex items-center gap-1.5">
              Monthly Price ($) <span className="text-red-500">*</span>
            </label>
            <Input
              type="number"
              value={formData.monthly_price}
              onChange={(e) => setFormData({ ...formData, monthly_price: e.target.value })}
              placeholder="0.00"
              className={`h-11 bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus-visible:ring-[#8f1cf7] ${errors.monthly_price ? 'border-red-500' : ''}`}
              disabled={isLoading}
            />
            {errors.monthly_price && <p className="text-[11px] text-red-500 ml-1">{errors.monthly_price}</p>}
          </div>

          <div className="space-y-1.5">
            <label className="text-[13px] font-semibold text-[#9ca3af] flex items-center gap-1.5">
              Description
            </label>
            <Textarea
              value={formData.description}
              onChange={(e) => setFormData({ ...formData, description: e.target.value })}
              placeholder="Summary of this plan..."
              className="min-h-[80px] bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a] focus-visible:ring-[#8f1cf7] resize-none"
              disabled={isLoading}
            />
          </div>

          {/* Features Section */}
          <div className="space-y-3">
            <label className="text-[13px] font-semibold text-[#9ca3af]">
              Plan Features
            </label>
            <div className="flex gap-2">
              <Input
                value={newFeature}
                onChange={(e) => setNewFeature(e.target.value)}
                placeholder="Add a feature..."
                className="h-10 bg-[#1f2024] border-[#3a3a42] text-[#E5E7EB] placeholder:text-[#71717a]"
                onKeyDown={(e) => e.key === 'Enter' && (e.preventDefault(), handleAddFeature())}
              />
              <Button 
                type="button" 
                onClick={handleAddFeature}
                variant="outline"
                className="h-10 px-3 bg-[#2c2d31] border-[#383838] text-[#E5E7EB] hover:bg-[#2d2f34]"
              >
                <Plus className="w-4 h-4" />
              </Button>
            </div>
            
            <div className="space-y-2 max-h-[200px] overflow-y-auto pr-1">
              {formData.features.map((feature, idx) => (
                <div key={idx} className="flex items-center justify-between gap-3 p-2.5 bg-[#1f2024] border border-[#383838] rounded-lg group">
                  <span className="text-sm text-[#9ca3af]">{feature}</span>
                  <button
                    onClick={() => handleRemoveFeature(idx)}
                    className="p-1 text-[#71717a] hover:text-red-500 hover:bg-[#2d2f34] rounded transition-all opacity-0 group-hover:opacity-100"
                  >
                    <X className="w-4 h-4" />
                  </button>
                </div>
              ))}
              {formData.features.length === 0 && (
                <p className="text-xs text-[#71717a] italic text-center py-2">No features added yet</p>
              )}
            </div>
          </div>
        </div>

        <DialogFooter className="px-6 py-4 border-t border-[#383838] flex items-center justify-end gap-3 bg-[#1f2024]/60 sticky bottom-0">
          <Button
            variant="ghost"
            onClick={onClose}
            disabled={isLoading}
            className="text-[#9ca3af] hover:bg-[#2d2f34] hover:text-[#E5E7EB]"
          >
            Cancel
          </Button>
          <Button
            onClick={handleSubmit}
            disabled={isLoading}
            className="bg-[#8f1cf7] hover:bg-[#7a15d4] text-white px-8 h-10 rounded-lg shadow-sm font-medium transition-all"
          >
            {isLoading ? 'Saving...' : mode === 'add' ? 'Create Tier' : 'Save Changes'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};
