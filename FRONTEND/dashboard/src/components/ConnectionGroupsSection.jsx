import React, { useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  Layers,
  Loader2,
  Plus,
  RefreshCw,
  Trash2,
  X,
} from 'lucide-react';
import {
  useGetConnectionsQuery,
  useGetConnectionGroupsQuery,
  useGetConnectionGroupByIdQuery,
  useCreateConnectionGroupMutation,
  useDeleteConnectionGroupMutation,
  useAddConnectionGroupMemberMutation,
  useRemoveConnectionGroupMemberMutation,
  useUpdateConnectionGroupMutation,
  useEvaluateConnectionGroupMutation,
  useEnsureConnectionGroupMetakbMutation,
  useConfirmConnectionGroupEdgeMutation,
  useRejectConnectionGroupEdgeMutation,
  useManualConnectionGroupEdgeMutation,
} from '../store/api/connectionsApi';
import { showToast } from '../utils/toastUtils';

import { EMPTY_ARRAY } from '../utils/emptyArray';

const STATUS_STYLES = {
  draft: 'bg-gray-100 text-gray-700',
  pending_relatedness: 'bg-yellow-100 text-yellow-800',
  pending_confirm: 'bg-amber-100 text-amber-800',
  pending_metakb: 'bg-blue-100 text-blue-800',
  active: 'bg-emerald-100 text-emerald-800',
  rejected: 'bg-red-100 text-red-800',
};

function StatusBadge({ status }) {
  const cls = STATUS_STYLES[status] || 'bg-gray-100 text-gray-700';
  return (
    <span className={`inline-flex items-center px-2 py-0.5 rounded text-xs font-medium ${cls}`}>
      {status}
    </span>
  );
}

function EvidencePanel({ group, onConfirm, onReject, confirming, rejecting }) {
  const report = group?.last_report || {};
  const tier = report.tier;
  const message = report.message || report.stages?.relatedness?.message || report.stages?.pre_relatedness?.message;
  const proposed = (group?.join_edges || []).filter((e) => e.status === 'proposed');
  const approved = (group?.join_edges || []).filter((e) =>
    ['auto_approved', 'user_confirmed'].includes(e.status)
  );

  return (
    <div className="mt-3 space-y-3 text-sm">
      {message && (
        <div
          className={`rounded-lg border px-3 py-2 ${
            tier === 'reject'
              ? 'border-red-200 bg-red-50 text-red-800'
              : tier === 'ambiguous'
                ? 'border-amber-200 bg-amber-50 text-amber-900'
                : 'border-emerald-200 bg-emerald-50 text-emerald-900'
          }`}
        >
          {message}
        </div>
      )}

      {approved.length > 0 && (
        <div>
          <div className="font-medium text-gray-800 mb-1">Approved join keys</div>
          <ul className="space-y-1">
            {approved.map((e) => (
              <li key={e.id} className="text-gray-700 font-mono text-xs">
                {e.from_table}.{e.from_field} → {e.to_table}.{e.to_field}{' '}
                <span className="text-gray-400">({Math.round(e.confidence)}%)</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {proposed.length > 0 && (
        <div>
          <div className="font-medium text-gray-800 mb-1">Confirm join keys</div>
          <ul className="space-y-2">
            {proposed.map((e) => (
              <li
                key={e.id}
                className="flex flex-wrap items-center justify-between gap-2 rounded border border-gray-200 bg-white px-3 py-2"
              >
                <span className="font-mono text-xs text-gray-800">
                  {e.from_table}.{e.from_field} → {e.to_table}.{e.to_field}{' '}
                  <span className="text-gray-400">({Math.round(e.confidence)}%)</span>
                </span>
                <div className="flex gap-2">
                  <button
                    type="button"
                    disabled={confirming}
                    onClick={() => onConfirm(e.id)}
                    className="rounded bg-emerald-600 px-2 py-1 text-xs text-white hover:bg-emerald-700 disabled:opacity-50"
                  >
                    Confirm
                  </button>
                  <button
                    type="button"
                    disabled={rejecting}
                    onClick={() => onReject(e.id)}
                    className="rounded bg-white px-2 py-1 text-xs text-red-700 border border-red-200 hover:bg-red-50 disabled:opacity-50"
                  >
                    Reject
                  </button>
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}

      {report.stages?.pre_relatedness?.signals && (
        <details className="text-xs text-gray-500">
          <summary className="cursor-pointer">Pre-relatedness signals</summary>
          <pre className="mt-1 overflow-auto rounded bg-gray-50 p-2">
            {JSON.stringify(report.stages.pre_relatedness.signals, null, 2)}
          </pre>
        </details>
      )}
    </div>
  );
}

const ConnectionGroupsSection = ({ activeGroupId, onGroupSelect }) => {
  const { data: connections = EMPTY_ARRAY } = useGetConnectionsQuery();
  const {
    data: groups = EMPTY_ARRAY,
    isLoading,
    error,
    refetch,
  } = useGetConnectionGroupsQuery(undefined, {
    pollingInterval: 15000,
  });

  const [createOpen, setCreateOpen] = useState(false);
  const [groupName, setGroupName] = useState('');
  const [selectedIds, setSelectedIds] = useState([]);
  const [detailId, setDetailId] = useState(null);
  const [addMemberId, setAddMemberId] = useState('');
  const [renameOpen, setRenameOpen] = useState(false);
  const [renameValue, setRenameValue] = useState('');
  const [manualOpen, setManualOpen] = useState(false);
  const [manualForm, setManualForm] = useState({
    from_connection_id: '',
    from_table: '',
    from_field: '',
    to_connection_id: '',
    to_table: '',
    to_field: '',
  });

  const [createGroup, { isLoading: creating }] = useCreateConnectionGroupMutation();
  const [deleteGroup] = useDeleteConnectionGroupMutation();
  const [addMember] = useAddConnectionGroupMemberMutation();
  const [removeMember] = useRemoveConnectionGroupMemberMutation();
  const [updateGroup, { isLoading: renaming }] = useUpdateConnectionGroupMutation();
  const [evaluateGroup, { isLoading: evaluating }] = useEvaluateConnectionGroupMutation();
  const [ensureMetakb, { isLoading: ensuring }] = useEnsureConnectionGroupMetakbMutation();
  const [confirmEdge, { isLoading: confirming }] = useConfirmConnectionGroupEdgeMutation();
  const [rejectEdge, { isLoading: rejecting }] = useRejectConnectionGroupEdgeMutation();
  const [manualEdge, { isLoading: mapping }] = useManualConnectionGroupEdgeMutation();

  const {
    data: detailGroup,
    refetch: refetchDetail,
  } = useGetConnectionGroupByIdQuery(detailId, {
    skip: !detailId,
    pollingInterval: detailId ? 8000 : 0,
  });

  useEffect(() => {
    if (!detailId && groups.length > 0) {
      // keep closed by default
    }
  }, [detailId, groups.length]);

  const connectionOptions = useMemo(
    () =>
      connections.map((c) => ({
        id: c.id,
        label: `${c.connectionName || c.connection_name || c.id} (${c.type})`,
      })),
    [connections]
  );

  const toggleSelected = (id) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]
    );
  };

  const handleCreate = async () => {
    if (!groupName.trim() || selectedIds.length < 1) {
      showToast('GENERIC_ERROR', 'Name and at least one connection required');
      return;
    }
    try {
      const result = await createGroup({
        name: groupName.trim(),
        members: selectedIds.map((id, idx) => ({
          connection_id: id,
          role: idx === 0 ? 'primary' : 'secondary',
        })),
      }).unwrap();
      showToast('GENERIC_SUCCESS', `Group created (${result.status})`);
      setCreateOpen(false);
      setGroupName('');
      setSelectedIds([]);
      setDetailId(result.id);
      refetch();
    } catch (err) {
      showToast('GENERIC_ERROR', err?.data?.detail || err?.message || 'Failed to create group');
    }
  };

  const handleAddMember = async () => {
    if (!detailId || !addMemberId) return;
    try {
      const result = await addMember({
        groupId: detailId,
        connection_id: Number(addMemberId),
      }).unwrap();
      showToast('GENERIC_SUCCESS', `Member added (${result.status})`);
      setAddMemberId('');
      refetchDetail();
      refetch();
    } catch (err) {
      showToast('GENERIC_ERROR', err?.data?.detail || err?.message || 'Failed to add member');
    }
  };

  const handleRemoveMember = async (connectionId) => {
    if (!detailId || !connectionId) return;
    try {
      await removeMember({ groupId: detailId, connectionId: Number(connectionId) }).unwrap();
      showToast('GENERIC_SUCCESS', 'Member removed');
      refetchDetail();
      refetch();
    } catch (err) {
      showToast('GENERIC_ERROR', err?.data?.detail || err?.message || 'Failed to remove member');
    }
  };

  const handleRename = async () => {
    if (!detailId || !renameValue.trim()) return;
    try {
      await updateGroup({ groupId: detailId, name: renameValue.trim() }).unwrap();
      showToast('GENERIC_SUCCESS', 'Group renamed');
      setRenameOpen(false);
      refetchDetail();
      refetch();
    } catch (err) {
      showToast('GENERIC_ERROR', err?.data?.detail || err?.message || 'Failed to rename group');
    }
  };

  const handleManual = async () => {
    if (!detailId) return;
    try {
      await manualEdge({
        groupId: detailId,
        from_connection_id: Number(manualForm.from_connection_id),
        from_table: manualForm.from_table.trim(),
        from_field: manualForm.from_field.trim(),
        to_connection_id: Number(manualForm.to_connection_id),
        to_table: manualForm.to_table.trim(),
        to_field: manualForm.to_field.trim(),
      }).unwrap();
      showToast('GENERIC_SUCCESS', 'Manual join key saved');
      setManualOpen(false);
      refetchDetail();
      refetch();
    } catch (err) {
      showToast('GENERIC_ERROR', err?.data?.detail || err?.message || 'Manual map failed');
    }
  };

  const activeDetail = detailGroup || groups.find((g) => g.id === detailId);

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-3">
        <div>
          <h3 className="text-lg font-semibold text-white flex items-center gap-2">
            <Layers className="w-5 h-5" />
            Connection Groups
          </h3>
          <p className="text-sm text-gray-400 mt-1">
            Group related databases (e.g. MySQL + Mongo) after pre-check and relatedness pass.
          </p>
        </div>
        <div className="flex gap-2">
          <button
            type="button"
            onClick={() => refetch()}
            className="inline-flex items-center gap-1 rounded border border-gray-600 px-3 py-1.5 text-sm text-gray-200 hover:bg-gray-800"
          >
            <RefreshCw className="w-4 h-4" />
            Refresh
          </button>
          <button
            type="button"
            onClick={() => setCreateOpen(true)}
            className="inline-flex items-center gap-1 rounded bg-indigo-600 px-3 py-1.5 text-sm text-white hover:bg-indigo-500"
          >
            <Plus className="w-4 h-4" />
            New group
          </button>
        </div>
      </div>

      {isLoading && (
        <div className="flex items-center gap-2 text-gray-400 text-sm">
          <Loader2 className="w-4 h-4 animate-spin" /> Loading groups…
        </div>
      )}
      {error && (
        <div className="rounded border border-red-500/40 bg-red-950/40 px-3 py-2 text-sm text-red-200">
          Failed to load groups
        </div>
      )}

      <div className="grid gap-3">
        {groups.map((g) => (
          <div
            key={g.id}
            className={`rounded-lg border px-4 py-3 ${
              activeGroupId === g.id || detailId === g.id
                ? 'border-indigo-400 bg-indigo-950/30'
                : 'border-gray-700 bg-gray-900/40'
            }`}
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <div className="flex items-center gap-2">
                  <span className="font-medium text-white">{g.name}</span>
                  <StatusBadge status={g.status} />
                </div>
                <div className="mt-1 text-xs text-gray-400">
                  {(g.members || [])
                    .map((m) => {
                      const name = m.connection_name || m.connection_id;
                      // A member that is not active is a problem the user
                      // must see without opening the group.
                      if (!m.member_status || m.member_status === 'active') {
                        return name;
                      }
                      return `${name} (${m.member_status})`;
                    })
                    .join(' · ') || 'No members'}
                  {(() => {
                    const approved = (g.join_edges || []).filter((e) =>
                      e.status === 'auto_approved' || e.status === 'user_confirmed'
                    ).length;
                    return approved > 0
                      ? ` · ${approved} approved join key${approved === 1 ? '' : 's'}`
                      : '';
                  })()}
                </div>
              </div>
              <div className="flex flex-wrap gap-2">
                {onGroupSelect && g.status === 'active' && (
                  <button
                    type="button"
                    onClick={() => {
                      onGroupSelect(g.id);
                      showToast('GENERIC_SUCCESS', `Using group "${g.name}" in chat`);
                    }}
                    className="rounded bg-emerald-700 px-2 py-1 text-xs text-white hover:bg-emerald-600"
                  >
                    Use in chat
                  </button>
                )}
                {onGroupSelect && g.status === 'pending_metakb' && (
                  <button
                    type="button"
                    disabled
                    title="Finish MetaKB indexing before using this group in chat"
                    className="rounded bg-gray-700 px-2 py-1 text-xs text-gray-400 cursor-not-allowed"
                  >
                    Use in chat
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setDetailId(g.id)}
                  className="rounded border border-gray-600 px-2 py-1 text-xs text-gray-200 hover:bg-gray-800"
                >
                  Details
                </button>
                <button
                  type="button"
                  onClick={async () => {
                    if (!window.confirm(`Delete group "${g.name}"?`)) return;
                    try {
                      await deleteGroup(g.id).unwrap();
                      if (detailId === g.id) setDetailId(null);
                      showToast('GENERIC_SUCCESS', 'Group deleted');
                    } catch (err) {
                      showToast('GENERIC_ERROR', err?.data?.detail || 'Delete failed');
                    }
                  }}
                  className="rounded border border-red-800 px-2 py-1 text-xs text-red-300 hover:bg-red-950"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </div>
            </div>
          </div>
        ))}
        {!isLoading && groups.length === 0 && (
          <div className="rounded border border-dashed border-gray-700 px-4 py-8 text-center text-sm text-gray-400">
            No groups yet. Create one from two or more connections.
          </div>
        )}
      </div>

      {activeDetail && (
        <div className="rounded-lg border border-gray-700 bg-gray-900/60 p-4">
          <div className="flex items-start justify-between gap-2">
            <div>
              <h4 className="text-white font-medium">{activeDetail.name}</h4>
              <div className="mt-1 flex items-center gap-2">
                <StatusBadge status={activeDetail.status} />
                <span className="text-xs text-gray-400">
                  pre {activeDetail.pre_score ?? '—'} · relatedness{' '}
                  {activeDetail.relatedness_score ?? '—'}
                </span>
              </div>
            </div>
            <button type="button" onClick={() => setDetailId(null)} className="text-gray-400 hover:text-white">
              <X className="w-4 h-4" />
            </button>
          </div>

          <EvidencePanel
            group={activeDetail}
            confirming={confirming}
            rejecting={rejecting}
            onConfirm={async (edgeId) => {
              try {
                await confirmEdge({ groupId: activeDetail.id, edge_id: edgeId }).unwrap();
                showToast('GENERIC_SUCCESS', 'Join key confirmed');
                refetchDetail();
                refetch();
              } catch (err) {
                showToast('GENERIC_ERROR', err?.data?.detail || 'Confirm failed');
              }
            }}
            onReject={async (edgeId) => {
              try {
                await rejectEdge({ groupId: activeDetail.id, edge_id: edgeId }).unwrap();
                showToast('GENERIC_SUCCESS', 'Join key rejected');
                refetchDetail();
                refetch();
              } catch (err) {
                showToast('GENERIC_ERROR', err?.data?.detail || 'Reject failed');
              }
            }}
          />

          <div className="mt-4 flex flex-wrap gap-2">
            <button
              type="button"
              disabled={evaluating}
              onClick={async () => {
                try {
                  await evaluateGroup(activeDetail.id).unwrap();
                  refetchDetail();
                  refetch();
                } catch (err) {
                  showToast('GENERIC_ERROR', err?.data?.detail || 'Evaluate failed');
                }
              }}
              className="inline-flex items-center gap-1 rounded border border-gray-600 px-3 py-1.5 text-xs text-gray-200 hover:bg-gray-800 disabled:opacity-50"
            >
              {evaluating ? <Loader2 className="w-3 h-3 animate-spin" /> : <RefreshCw className="w-3 h-3" />}
              Re-evaluate
            </button>
            <button
              type="button"
              disabled={ensuring}
              onClick={async () => {
                try {
                  await ensureMetakb(activeDetail.id).unwrap();
                  refetchDetail();
                  refetch();
                } catch (err) {
                  showToast('GENERIC_ERROR', err?.data?.detail || 'MetaKB ensure failed');
                }
              }}
              className="inline-flex items-center gap-1 rounded border border-blue-700 px-3 py-1.5 text-xs text-blue-200 hover:bg-blue-950 disabled:opacity-50"
            >
              {ensuring ? <Loader2 className="w-3 h-3 animate-spin" /> : <CheckCircle2 className="w-3 h-3" />}
              Ensure MetaKB
            </button>
            <button
              type="button"
              onClick={() => setManualOpen((v) => !v)}
              className="rounded border border-amber-700 px-3 py-1.5 text-xs text-amber-200 hover:bg-amber-950"
            >
              Manual join key
            </button>
          </div>

          {/* Members, each removable. Removing a member was a dead endpoint:
              the UI had no control for it, so a connection could be added to a
              group and never taken out. */}
          {(activeDetail.members || []).length > 0 ? (
            <div className="mt-4">
              <label className="block text-xs text-gray-400 mb-1">Members</label>
              <ul className="flex flex-col gap-1.5">
                {(activeDetail.members || []).map((m) => (
                  <li
                    key={m.connection_id}
                    className="flex items-center justify-between gap-2 rounded border border-gray-800 bg-gray-900/40 px-2.5 py-1.5 text-xs text-gray-200"
                  >
                    <span className="truncate">
                      {m.connection_name || `Connection ${m.connection_id}`}
                      {m.role ? (
                        <span className="ml-2 text-[10px] uppercase tracking-wide text-gray-500">
                          {m.role}
                        </span>
                      ) : null}
                      {/* The API returns the per-member status and MetaKB
                          readiness; they were never rendered, so a failed or
                          pending member looked the same as a ready one. */}
                      {m.member_status ? (
                        <span
                          className={`ml-2 text-[10px] uppercase tracking-wide ${
                            m.member_status === 'active'
                              ? 'text-emerald-400'
                              : m.member_status === 'rejected'
                                ? 'text-red-400'
                                : 'text-amber-400'
                          }`}
                        >
                          {m.member_status}
                        </span>
                      ) : null}
                      {m.metakb_ready === false ? (
                        <span className="ml-2 text-[10px] uppercase tracking-wide text-amber-400">
                          MetaKB pending
                        </span>
                      ) : null}
                    </span>
                    <button
                      type="button"
                      onClick={() => handleRemoveMember(m.connection_id)}
                      className="shrink-0 rounded border border-red-800 px-2 py-1 text-[11px] text-red-300 hover:bg-red-950"
                    >
                      Remove
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}

          {/* Rename. There was no route and no control for it, so a group
              could not be renamed once created. */}
          <div className="mt-4 flex flex-wrap items-end gap-2">
            <div className="flex-1 min-w-[180px]">
              <label className="block text-xs text-gray-400 mb-1">Group name</label>
              {renameOpen ? (
                <div className="flex items-center gap-2">
                  <input
                    value={renameValue}
                    onChange={(e) => setRenameValue(e.target.value)}
                    className="w-full rounded border border-gray-700 bg-gray-950 px-2 py-1.5 text-sm text-white"
                    placeholder="New name"
                  />
                  <button
                    type="button"
                    onClick={handleRename}
                    disabled={renaming || !renameValue.trim()}
                    className="rounded bg-indigo-600 px-3 py-1.5 text-sm text-white hover:bg-indigo-500 disabled:opacity-50"
                  >
                    Save
                  </button>
                  <button
                    type="button"
                    onClick={() => setRenameOpen(false)}
                    className="rounded border border-gray-700 px-3 py-1.5 text-sm text-gray-300 hover:bg-gray-800"
                  >
                    Cancel
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  onClick={() => {
                    setRenameValue(activeDetail.name || '');
                    setRenameOpen(true);
                  }}
                  className="rounded border border-gray-700 px-3 py-1.5 text-sm text-gray-200 hover:bg-gray-800"
                >
                  Rename group
                </button>
              )}
            </div>
          </div>

          <div className="mt-4 flex flex-wrap items-end gap-2">
            <div className="flex-1 min-w-[180px]">
              <label className="block text-xs text-gray-400 mb-1">Add connection</label>
              <select
                value={addMemberId}
                onChange={(e) => setAddMemberId(e.target.value)}
                className="w-full rounded border border-gray-700 bg-gray-950 px-2 py-1.5 text-sm text-white"
              >
                <option value="">Select…</option>
                {connectionOptions
                  .filter(
                    (c) =>
                      !(activeDetail.members || []).some((m) => Number(m.connection_id) === Number(c.id))
                  )
                  .map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.label}
                    </option>
                  ))}
              </select>
            </div>
            <button
              type="button"
              onClick={handleAddMember}
              disabled={!addMemberId}
              className="rounded bg-indigo-600 px-3 py-1.5 text-sm text-white hover:bg-indigo-500 disabled:opacity-50"
            >
              Add
            </button>
          </div>

          {manualOpen && (
            <div className="mt-4 grid gap-2 rounded border border-amber-800/50 bg-amber-950/20 p-3 md:grid-cols-2">
              {[
                ['from_connection_id', 'From connection id'],
                ['from_table', 'From table'],
                ['from_field', 'From field'],
                ['to_connection_id', 'To connection id'],
                ['to_table', 'To table'],
                ['to_field', 'To field'],
              ].map(([key, label]) => (
                <label key={key} className="text-xs text-gray-300">
                  {label}
                  <input
                    value={manualForm[key]}
                    onChange={(e) => setManualForm((f) => ({ ...f, [key]: e.target.value }))}
                    className="mt-1 w-full rounded border border-gray-700 bg-gray-950 px-2 py-1 text-sm text-white"
                  />
                </label>
              ))}
              <div className="md:col-span-2">
                <button
                  type="button"
                  disabled={mapping}
                  onClick={handleManual}
                  className="rounded bg-amber-600 px-3 py-1.5 text-sm text-white hover:bg-amber-500 disabled:opacity-50"
                >
                  {mapping ? 'Saving…' : 'Save manual map'}
                </button>
              </div>
            </div>
          )}

          {activeDetail.status === 'rejected' && (
            <div className="mt-3 flex items-start gap-2 text-sm text-red-300">
              <AlertCircle className="w-4 h-4 mt-0.5 shrink-0" />
              Hard blocked by relatedness. Use manual join key if you are sure, or create a separate group.
            </div>
          )}
        </div>
      )}

      {createOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
          <div className="w-full max-w-lg rounded-xl border border-gray-700 bg-gray-900 p-5 shadow-xl">
            <div className="flex items-center justify-between mb-4">
              <h4 className="text-white font-semibold">Create connection group</h4>
              <button type="button" onClick={() => setCreateOpen(false)} className="text-gray-400 hover:text-white">
                <X className="w-4 h-4" />
              </button>
            </div>
            <label className="block text-sm text-gray-300 mb-3">
              Group name
              <input
                value={groupName}
                onChange={(e) => setGroupName(e.target.value)}
                placeholder="CHAT APP"
                className="mt-1 w-full rounded border border-gray-700 bg-gray-950 px-3 py-2 text-white"
              />
            </label>
            <div className="mb-4">
              <div className="text-sm text-gray-300 mb-2">Members</div>
              <div className="max-h-56 overflow-auto space-y-1 rounded border border-gray-800 p-2">
                {connectionOptions.map((c) => (
                  <label key={c.id} className="flex items-center gap-2 text-sm text-gray-200 px-1 py-1 hover:bg-gray-800 rounded">
                    <input
                      type="checkbox"
                      checked={selectedIds.includes(c.id)}
                      onChange={() => toggleSelected(c.id)}
                    />
                    {c.label}
                  </label>
                ))}
                {connectionOptions.length === 0 && (
                  <div className="text-xs text-gray-500 px-1 py-2">No connections available</div>
                )}
              </div>
            </div>
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setCreateOpen(false)}
                className="rounded border border-gray-600 px-3 py-1.5 text-sm text-gray-200"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={creating}
                onClick={handleCreate}
                className="rounded bg-indigo-600 px-3 py-1.5 text-sm text-white hover:bg-indigo-500 disabled:opacity-50"
              >
                {creating ? 'Creating…' : 'Create & evaluate'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

export default ConnectionGroupsSection;
