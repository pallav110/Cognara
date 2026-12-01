import React, { useRef, useEffect, useState } from 'react';
import fallbackPreview from '../assets/charts/fallback_preview.png';
import ReactDOM from 'react-dom';
import { useNavigate } from 'react-router-dom';
import {
  LayoutDashboard,
  Plus,
  Pin,
  Clock,
  BarChart2,
  TrendingUp,
  Package,
  Users,
  Eye,
  MoreHorizontal,
  Download,
  Share2,
  Pencil,
  Trash2,
  PinOff,
} from 'lucide-react';

function formatTimeAgo(dateString) {
  if (!dateString) return '';
  const now = new Date();
  const date = new Date(dateString);
  const diffInSeconds = Math.floor((now - date) / 1000);
  if (diffInSeconds < 60) return 'Just now';
  if (diffInSeconds < 3600) return `${Math.floor(diffInSeconds / 60)}h ago`;
  if (diffInSeconds < 86400) return `${Math.floor(diffInSeconds / 3600)}h ago`;
  const days = Math.floor(diffInSeconds / 86400);
  if (days === 1) return 'Yesterday';
  return `${days}d ago`;
}

const ICON_COLORS = [
  { bg: '#F3BB411A', border: '#F3BB41', icon: '#F3BB41' },
  { bg: '#ED2FCA1A', border: '#ED2FCA', icon: '#ED2FCA' },
  { bg: '#BF53F01A', border: '#BF53F0', icon: '#BF53F0' },
];

const CARD_ICONS = [BarChart2, TrendingUp, Package, Users, Eye, LayoutDashboard];

function getIconStyle(index) {
  return {
    color: ICON_COLORS[index % ICON_COLORS.length],
    Icon: CARD_ICONS[index % CARD_ICONS.length],
  };
}

function Badge({ isDefault }) {
  return (
    <span
      className="inline-flex items-center justify-center w-fit h-[25px] px-2 py-1 rounded-[6px] border border-[#38BDF833] text-white font-sans text-[11px] font-medium leading-[13px] tracking-normal text-center"
      style={{ background: isDefault ? '#2563EB' : '#10B981' }}
    >
      {isDefault ? 'Pre built' : 'User built'}
    </span>
  );
}

/* ── Dropdown menu ── */
function ItemMenu({ item, type, onMenuAction, onClose, openUpward }) {
  const isDefault = item.is_default;

  const actions = [
    { key: 'pin',      label: item.is_pinned ? 'Unpin' : 'Pin', Icon: item.is_pinned ? PinOff : Pin, danger: false },
    { key: 'share',    label: 'Share PDF',     Icon: Share2,   danger: false },
    { key: 'download', label: 'Download PDF',  Icon: Download, danger: false },
    ...(!isDefault ? [
      { key: 'rename', label: 'Rename',        Icon: Pencil,   danger: false },
      { key: 'delete', label: 'Delete',        Icon: Trash2,   danger: true  },
    ] : []),
  ];

  return (
    <div
      className={`absolute child-dropdown right-0 w-40 bg-[#1f2024] border border-[#383838] rounded-xl shadow-xl z-[99999] overflow-hidden py-1 ${openUpward ? 'bottom-6' : 'top-6'}`}
      onMouseDown={(e) => e.stopPropagation()} /* prevent document mousedown from closing menu before click fires */
    >
      {actions.map(({ key, label, Icon: ActionIcon, danger }) => (
        <button
          key={key}
          onClick={(e) => {
            e.stopPropagation();
            onMenuAction(key, item);
            onClose();
          }}
          className={`w-full flex items-center gap-2 px-3 py-2 text-xs transition-colors hover:bg-white/5 ${
            danger ? 'text-red-400' : 'text-gray-300'
          }`}
        >
          <ActionIcon className="flex-shrink-0" size={16} />
          <span>{label}</span>
        </button>
      ))}
    </div>
  );
}

/* ── Pinned card ── */
function ItemCard({ item, index, onClick, menuOpenId, setMenuOpenId, type, onMenuAction }) {
  const { color, Icon } = getIconStyle(index);
  const timeStr = formatTimeAgo(item.updated_at || item.created_at);
  const menuKey = `pinned-${item.id}`;
  const isMenuOpen = menuOpenId === menuKey;
  const cover = item.dashboard_cover_url || fallbackPreview;

  return (
    <button
      onClick={() => onClick(item)}
      className="group relative flex flex-col items-start hover:bg-[#15161A] rounded-[12px] transform-gpu transition-all duration-200 ease-out active:scale-[0.99] text-left overflow-visible border border-[#383838] [&:has(.child-dropdown)]:z-1"
      style={{
        width: '183.3333282470703px',
        height: '143px',
        opacity: 1,
        padding: '12px',
        background: '#15161A',
      }}
    >
      {/* Preview image / fallback — image card 160×69 per spec */}
      <div
        className="relative overflow-hidden bg-[#1a1b20] flex-shrink-0 rounded-lg self-center"
        style={{ width: 160, height: 69, opacity: 1 }}
      >
        {cover ? (
          <>
            <img
              src={cover}
              alt=""
              className="w-full h-full object-cover rounded-lg transition-all duration-300 scale-125 group-hover:blur-sm"
            />
            <div className="absolute inset-0 flex items-center justify-center opacity-0 group-hover:opacity-100 transition-opacity duration-300">
              <Eye className="flex-shrink-0 text-white drop-shadow-lg" size={16} />
            </div>
          </>
        ) : (
          <div className="w-full h-full flex items-center justify-center">
            <div className="w-10 h-10 rounded-xl flex items-center justify-center border" style={{ background: color.bg, borderColor: color.border }}>
              <Icon className="flex-shrink-0" size={16} style={{ color: color.icon }} />
            </div>
          </div>
        )}
      </div>

      {/* Name + badge + time */}
      <div className="w-full mt-[4px] m-0 p-0 flex flex-col justify-between h-full">
        <p className="font-sans text-[15px] font-medium leading-[17px] tracking-normal text-white line-clamp-1 m-0 p-0">
          {item.name || item.displayName || 'Untitled'}
        </p>
        <div className="flex items-center justify-between w-full m-0 p-0">
          <Badge isDefault={item.is_default} />
          <div className="relative">
            <button
              onClick={(e) => { e.stopPropagation(); setMenuOpenId(isMenuOpen ? null : menuKey); }}
              className="p-0 m-0 text-white/60 hover:text-white transition-all duration-200"
            >
              <MoreHorizontal className="flex-shrink-0" size={16} />
            </button>
            {isMenuOpen && (
              <ItemMenu item={item} type={type} onMenuAction={onMenuAction} onClose={() => setMenuOpenId(null)} />
            )}
          </div>
        </div>
      </div>
    </button>
  );
}

/* ── Recent list row ── */
function ListItem({ item, onClick, menuOpenId, setMenuOpenId, type, onMenuAction }) {
  const timeStr = formatTimeAgo(item.updated_at || item.created_at);
  const menuKey = `recent-${item.id}`;
  const isMenuOpen = menuOpenId === menuKey;
  const cover = item.dashboard_cover_url || fallbackPreview;

  return (
    <div className="group relative border border-[#383838] flex items-center gap-3 w-full h-[85px] px-[8px] py-[16px] hover:bg-white/5 rounded-xl transform-gpu transition-all duration-200 ease-out">
      {/* Clickable area */}
      <button onClick={() => onClick(item)} className="flex items-center gap-3 flex-1 min-w-0 text-left">
        {/* Thumbnail */}
        <div className="relative w-28 h-16 rounded-lg flex-shrink-0 overflow-hidden bg-[#1a1b20] border border-[#383838]">
          <img
            src={cover}
            alt=""
            className="w-full h-full object-cover transition-all duration-300 scale-125 group-hover:blur-sm"
          />
          <div className="absolute inset-0 flex items-center justify-center opacity-0 group-hover:opacity-100 transition-opacity duration-300">
            <Eye className="flex-shrink-0 text-white drop-shadow" size={16} />
          </div>
        </div>

        <div className="flex-1 min-w-0">
          <p className="text-[15px] font-semibold text-white truncate">
            {item.name || item.displayName || 'Untitled'}
          </p>
          {timeStr && <p className="text-[11px] text-white/40 mt-1">Updated {timeStr}</p>}
        </div>
      </button>

      <Badge isDefault={item.is_default} />

      <div className="flex items-center gap-1 flex-shrink-0 ml-1">
        <div className="relative">
          <button
            onClick={(e) => { e.stopPropagation(); setMenuOpenId(isMenuOpen ? null : menuKey); }}
            className="p-0.5 text-white/25 hover:text-white/70 transition-all duration-200"
          >
            <MoreHorizontal className="flex-shrink-0" size={16} />
          </button>
          {isMenuOpen && (
            <ItemMenu item={item} type={type} onMenuAction={onMenuAction} onClose={() => setMenuOpenId(null)} openUpward={true} />
          )}
        </div>
      </div>
    </div>
  );
}

/* ── Main panel ── */
const SidebarHoverPanel = ({
  type,
  pinnedItems = [],   // from API pinned_dashboards / filtered reports
  recentItems = [],   // from API dashboards / reports (already sorted)
  isVisible = true,
  anchorRect: _anchorRect,
  onClose,
  onPanelEnter,
  onCreateNew,
  onItemClick,
  onMenuAction,
}) => {
  const navigate = useNavigate();
  const panelRef = useRef(null);
  const [menuOpenId, setMenuOpenId] = useState(null);

  const leaveTimerRef = useRef(null);

  const isDashboard = type === 'dashboard';
  const label = isDashboard ? 'Dashboard' : 'Report';
  const viewAllPath = isDashboard ? '/dashboards/all' : '/reports/all';

  const PANEL_WIDTH = 598;
  const PANEL_HEIGHT = 592;
  const PANEL_LEFT = 208;
  const PANEL_TOP = 148;

  // Cleanup leave timer on unmount
  useEffect(() => () => { if (leaveTimerRef.current) clearTimeout(leaveTimerRef.current); }, []);

  // Close menu when clicking outside
  useEffect(() => {
    const handleClick = () => setMenuOpenId(null);
    document.addEventListener('mousedown', handleClick);
    return () => document.removeEventListener('mousedown', handleClick);
  }, []);

  useEffect(() => {
    const handleKeyDown = (e) => { if (e.key === 'Escape') onClose(); };
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [onClose]);

  const handleItemClick = (item) => {
    onClose();
    if (onItemClick) {
      onItemClick(item);
    } else if (isDashboard) {
      navigate(`/dashboard/${item.id}`);
    } else {
      navigate(`/reports/${item.id}`);
    }
  };

  const handleMenuAction = (action, item) => {
    if (onMenuAction) onMenuAction(action, item, type);
  };

  const handleViewAll = () => { onClose(); navigate(viewAllPath); };
  const handleCreateNew = () => { onClose(); if (onCreateNew) onCreateNew(); };

  const sharedItemProps = { menuOpenId, setMenuOpenId, type, onMenuAction: handleMenuAction };
  const keepPanelOpen = () => {
    if (leaveTimerRef.current) {
      clearTimeout(leaveTimerRef.current);
      leaveTimerRef.current = null;
    }
    onPanelEnter();
  };
  const scheduleCloseIfOutsidePanel = (relatedTarget) => {
    if (panelRef.current && relatedTarget && panelRef.current.contains(relatedTarget)) {
      return;
    }
    leaveTimerRef.current = setTimeout(onClose, 150);
  };

  return ReactDOM.createPortal(
    <div
      ref={panelRef}
      data-sidebar-hover-panel-root="true"
      className={`fixed z-[9999] transform-gpu transition-all duration-200 ease-out rounded-2xl ${
        isVisible ? 'opacity-100 translate-x-0 scale-100' : 'opacity-0 translate-x-1 scale-[0.98]'
      }`}
      style={{
        top: PANEL_TOP,
        left: PANEL_LEFT,
        width: PANEL_WIDTH,
        height: PANEL_HEIGHT,
        opacity: isVisible ? 1 : 0,
        // Keep pointer events active while visible; disable only once fully hidden
        pointerEvents: isVisible ? 'auto' : 'none',
      }}
      onMouseEnter={() => {
        keepPanelOpen();
      }}
      onMouseMove={keepPanelOpen}
      onMouseLeave={(e) => {
        // Keep a generous grace period so cursor travel from sidebar -> panel
        // does not accidentally close the flyout.
        scheduleCloseIfOutsidePanel(e.relatedTarget);
      }}
    >
      {/* Top bridge strip: prevents close near rounded top corners */}
      <div
        className="absolute -top-6 left-0 right-0 h-6 cursor-pointer"
        onMouseEnter={() => {
          keepPanelOpen();
        }}
        onMouseLeave={(e) => {
          scheduleCloseIfOutsidePanel(e.relatedTarget);
        }}
      />
      {/* Left-side bridge strip: covers tiny gap from rounded tab/panel corners */}
      <div
        className="absolute top-0 bottom-0 -left-12 w-12 cursor-pointer"
        onMouseEnter={() => {
          keepPanelOpen();
        }}
        onMouseLeave={(e) => {
          scheduleCloseIfOutsidePanel(e.relatedTarget);
        }}
      />
      {/* Right-side safe strip: keeps panel open on slight cursor overshoot */}
      <div
        className="absolute top-0 bottom-0 -right-8 w-8 cursor-pointer"
        onMouseEnter={() => {
          keepPanelOpen();
        }}
        onMouseLeave={(e) => {
          scheduleCloseIfOutsidePanel(e.relatedTarget);
        }}
      />
      {/* Bottom bridge strip: prevents close near rounded bottom corners */}
      <div
        className="absolute -bottom-6 left-0 right-0 h-6 cursor-pointer"
        onMouseEnter={() => {
          keepPanelOpen();
        }}
        onMouseLeave={(e) => {
          scheduleCloseIfOutsidePanel(e.relatedTarget);
        }}
      />
      <div
        className="relative w-full h-full rounded-2xl overflow-hidden"
        style={{
          backdropFilter: 'blur(24px)',
          WebkitBackdropFilter: 'blur(24px)',
          background: '#15161Acc',
          border: '1.5px solid #00E5FF66',
          boxShadow: '0px 0px 38.8px 0px #00E5FF33, 0px 4px 15.2px 0px #00E5FF1A',
        }}
      >
        {/* ── Content ── */}
        <div className="relative z-10 overflow-auto w-full h-full min-h-0">
          <div className="flex flex-col gap-[20px] px-[8px] py-[16px]">
        {/* ── Pinned ── */}
        <div>
          <div className="flex items-center gap-2 mb-[12px]">
            <Pin className="flex-shrink-0 text-[#7B5FFF]" size={16} />
            <span
              className={
                isDashboard
                  ? 'font-sans text-[15px] font-medium leading-[17px] tracking-normal text-[#B9BABB]'
                  : 'text-[15px] font-semibold text-[#B9BABB]'
              }
            >
              Pinned {label}s
            </span>
          </div>

          {pinnedItems.length > 0 ? (
            <div
              className="grid gap-2.5 justify-center"
              style={{ gridTemplateColumns: 'repeat(3, 183.3333282470703px)' }}
            >
              {pinnedItems.map((item, i) => (
                <ItemCard key={item.id} item={item} index={i} onClick={handleItemClick} {...sharedItemProps} />
              ))}
            </div>
          ) : (
            <div className="flex items-center gap-2 px-4 py-3 bg-white/[0.03] rounded-xl border border-white/10">
              <Pin className="flex-shrink-0 text-white/15" size={16} />
              <span className="text-[13px] text-white/25">No pinned {label.toLowerCase()}</span>
            </div>
          )}
        </div>

        {/* ── Recent ── */}
        <div>
          <div className="flex items-center gap-2 mb-[12px]">
            <Clock className="flex-shrink-0 text-white/50" size={16} />
            <span
              className={
                isDashboard
                  ? 'font-sans text-[15px] font-medium leading-[17px] tracking-normal text-[#B9BABB]'
                  : 'text-[15px] font-semibold text-[#B9BABB]'
              }
            >
              Recent {label}s
            </span>
          </div>

          {recentItems.length > 0 ? (
            <div className="flex flex-col gap-2">
              {recentItems.map((item, i) => (
                <ListItem key={item.id} item={item} index={i} onClick={handleItemClick} {...sharedItemProps} />
              ))}
            </div>
          ) : (
            <p className="px-2 py-3 text-[13px] text-white/25">No recent {label.toLowerCase()}s</p>
          )}
        </div>

        <div className="flex flex-col gap-[10px]">
          <div className="w-full border-b border-white/[0.08]" />

          {/* ── Actions ── */}
          <div className={`flex gap-2.5 ${isDashboard ? '' : 'justify-end'}`}>
            {isDashboard && (
              <button
                onClick={handleCreateNew}
                className="inline-flex items-center justify-center gap-2 h-[32px] px-[12px] py-[8px] rounded-[8px] text-white font-sans text-[13px] font-medium leading-[15px] tracking-normal transform-gpu transition-all duration-200 ease-out active:scale-[0.98] flex-shrink-0 whitespace-nowrap [background:linear-gradient(#15161A,#15161A)_padding-box,linear-gradient(265.69deg,#00E5FF_-4.26%,#7B5FFF_105.92%)_border-box] hover:[background:linear-gradient(rgba(110,99,255,0.15),rgba(110,99,255,0.15))_padding-box,linear-gradient(265.69deg,#00E5FF_-4.26%,#7B5FFF_105.92%)_border-box]"
                style={{ border: '1px solid transparent', borderRadius: '8px', opacity: 1 }}
              >
                <Plus className="flex-shrink-0" size={16} />
                <span>Create New Dashboards</span>
              </button>
            )}
            <button
              onClick={handleViewAll}
              className="flex items-center justify-center gap-2 h-[32px] px-[12px] py-[8px] rounded-[8px] border border-[#383838] text-white font-sans text-[13px] font-medium leading-[15px] tracking-normal hover:bg-[#7B5FFF]/15 transform-gpu transition-all duration-200 ease-out active:scale-[0.98]"
              style={{ opacity: 1 }}
            >
              <Eye className="flex-shrink-0" size={16} />
              <span>View All {label}s</span>
            </button>
          </div>
        </div>
          </div>
        </div>{/* ── end content column ── */}
      </div>
    </div>,
    document.body
  );
};

export default SidebarHoverPanel;
