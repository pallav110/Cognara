import React, { useState, useRef,useEffect  } from 'react';
import {ChevronDown,LogOut,Settings} from 'lucide-react';
import { resolveUserAvatar } from '../utils/userAvatar';
const UserProfile = ({ collapsed = false, user = null, onLogout, onSettingsClick }) => {
  const [showMenu, setShowMenu] = useState(false);
  
  const menuRef = useRef(null);
  const getUserDisplayName = () => {
    if (user?.name) {
      return user.name;
    }
    if (user?.username) {
      return user.username;
    }
    return 'User';
  };

  const getUserEmail = () => {
    return user?.email || user?.username || '';
  };

  const getUserAvatar = () => {
    const identifier = user?.email || user?.username || '';
    if (identifier === 'tres@spxbiai.com') {
      return '/tres_av.png';
    }
    return resolveUserAvatar(user, '/proactive.png');
  };

  const getUserInitial = () => {
    const name = getUserDisplayName();
    return name.charAt(0).toUpperCase();
  };
useEffect(() => {
  function handleClickOutside(event) {
    if (menuRef.current && !menuRef.current.contains(event.target)) {
      setShowMenu(false);
    }
   
  }

  document.addEventListener('mousedown', handleClickOutside);
  return () => {
    document.removeEventListener('mousedown', handleClickOutside);
  };
}, []);
  return (
    <div className={`border-t relative border-gray-200 p-0 `} ref={menuRef} >

      <div className={`flex items-center cursor-pointer rounded-md px-2 py-3 hover:bg-gray-50 ${collapsed ? 'justify-center mt-0' : 'space-x-2 sm:space-x-3'}`}  
       onClick={() => setShowMenu(!showMenu)}
     >
        <div className="w-6 h-6 sm:w-8 sm:h-8 bg-gray-600 rounded-full flex items-center justify-center flex-shrink-0 overflow-hidden">
          <img
            src={getUserAvatar()}
            alt="User Avatar"
            className="w-full h-full object-cover"
            onError={(e) => {
              e.target.style.display = 'none';
              e.target.nextSibling.style.display = 'flex';
            }}
          />
          <div className="w-full h-full bg-gray-600 rounded-full flex items-center justify-center" style={{ display: 'none' }}>
            <span className="text-white font-medium text-xs sm:text-sm">{getUserInitial()}</span>
          </div>
        </div>
        {!collapsed && (
          <div className="flex-1 min-w-0">
            <p className="text-xs sm:text-sm font-medium text-gray-800 truncate">{getUserDisplayName()}</p>
            <p className="text-xs text-gray-500 truncate">{getUserEmail()}</p>
          </div>
        )}
        <ChevronDown className={`w-4 h-4 transition-transform`} 
         />
      </div>

        {/* Popup Menu */}
                    {showMenu && (
                      <div ref={menuRef} className="absolute z-10 left-14 bottom-full mb-2 w-72 bg-white rounded-xl shadow-2xl border border-gray-200 overflow-hidden">
                         <div className={`flex items-center cursor-pointer rounded-md p-2 hover:bg-gray-50 ${collapsed ? 'justify-center mt-0' : 'space-x-2 sm:space-x-3 mt-2 sm:mt-3'}`}  
       onClick={() => setShowMenu(!showMenu)}
     >
        <div className="w-6 h-6 sm:w-8 sm:h-8 bg-gray-600 rounded-full flex items-center justify-center flex-shrink-0 overflow-hidden">
          <img
            src={getUserAvatar()}
            alt="User Avatar"
            className="w-full h-full object-cover"
            onError={(e) => {
              e.target.style.display = 'none';
              e.target.nextSibling.style.display = 'flex';
            }}
          />
          <div className="w-full h-full bg-gray-600 rounded-full flex items-center justify-center" style={{ display: 'none' }}>
            <span className="text-white font-medium text-xs sm:text-sm">{getUserInitial()}</span>
          </div>
        </div>
        {!collapsed && (
          <div className="flex-1 min-w-0">
            <p className="text-xs sm:text-sm font-medium text-gray-800 truncate">{getUserDisplayName()}</p>
            <p className="text-xs text-gray-500 truncate">{getUserEmail()}</p>
          </div>
        )}
      
      </div>
                        <button 
                          className="w-full flex items-center justify-between px-4 py-3 hover:bg-gray-50 transition-colors text-left group" 
                          onClick={() => {
                            setShowMenu(false);
                            onSettingsClick && onSettingsClick();
                          }}
                        >
                          <div className="flex items-center gap-3">
                            <Settings className="w-5 h-5 text-gray-500" />
                            <span className="text-gray-700 text-sm">Settings</span>
                          </div>
                        </button>
                        
                        <button 
                          className="w-full flex items-center justify-between px-4 py-3 hover:bg-gray-50 transition-colors text-left group" 
                          onClick={onLogout}
                        >
                          <div className="flex items-center gap-3">
                            <LogOut className="w-5 h-5 text-gray-500" />
                            <span className="text-gray-700 text-sm">Logout</span>
                          </div>
                        </button>
                      </div>
                    )}
    </div>
  );
};

export default UserProfile; 