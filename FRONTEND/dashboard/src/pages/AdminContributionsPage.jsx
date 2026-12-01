import React from 'react';
import MembersContributionsSection from '../components/MembersContributionsSection';
import '../styles/darkThemePurple.css';

const AdminContributionsPage = () => (
  <div className="dark-theme-purple p-6 min-h-full" style={{ background: 'var(--primary-bg)' }}>
    <MembersContributionsSection refetchTrigger={0} />
  </div>
);

export default AdminContributionsPage;
