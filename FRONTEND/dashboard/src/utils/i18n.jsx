// Language context and hooks
import { createContext, useContext, useState, useEffect } from 'react';

// Internationalization configuration
export const languages = {
  en: {
    name: 'English',
    flag: '🇺🇸'
  },
  fr: {
    name: 'Français',
    flag: '🇫🇷'
  }
};

// Translation keys
export const translations = {
  en: {
    // Login Page
    loginTitle: 'SPX AI Dashboard',
    emailLabel: 'Email',
    emailPlaceholder: 'Your email address',
    passwordLabel: 'Password',
    passwordPlaceholder: 'Your password',
    loginButton: 'Login',
    continueButton: 'Continue',
    orSeparator: 'OR',
    continueWithGoogle: 'Continue with Google',
    continueWithMicrosoft: 'Continue with Microsoft',
    continueWithGitHub: 'Continue with GitHub',
    noAccountText: "Don't have an account?",
    signUpLink: 'Sign up',
    
    // Register Page
    registerTitle: 'Sign up for SPX AI Dashboard',
    firstNameLabel: 'First name',
    firstNamePlaceholder: 'Your first name',
    lastNameLabel: 'Last name',
    lastNamePlaceholder: 'Your last name',
    hasAccountText: 'Already have an account?',
    signInLink: 'Sign in',
    termsText: 'By creating an account, you agree to the',
    termsLink: 'Terms of Service',
    andText: 'and',
    privacyLink: 'Privacy Policy',
    
    // Header
    dashboardTitle: 'SPX AI Dashboard',
    databaseExplorer: 'Database Explorer',
    logout: 'Logout',
    
    // Sidebar Navigation
    home: 'Home',
    dashboard: 'Dashboard',
    chat: 'Chat',
    sources: 'Sources',
    sql: 'Database Explorer',
    report: 'Reports',
    settings: 'Settings',
    newConnection: 'New Connection',
    
    // Welcome Page
    welcomeTitle: 'Welcome to SPX AI Dashboard',
    welcomeSubtitle: 'Your intelligent database exploration platform',
    getStarted: 'Get Started',
    exploreDatabases: 'Explore Databases',
    connectDatabase: 'Connect Database',
    recentConnections: 'Recent Connections',
    noRecentConnections: 'No recent connections',
    quickActions: 'Quick Actions',
    newQuery: 'New Query',
    viewTables: 'View Tables',
    viewDashboards: 'View Dashboards',
    exportDataAction: 'Export Data',
    createReports: 'Create Reports',
    allSystemsOnline: 'All systems online',
    recentActivity: 'Recent Activity',
    teamMembers: 'Team Members',
    queriesToday: 'Queries Today',
    dashboards: 'Dashboards',
    query: 'Query',
    chart: 'Chart',
    data: 'Data',
    connect: 'Connect',
    view: 'View',
    startChat: 'Start Chat',
    create: 'Create',
    
    // Chat Interface
    chatTitle: 'AI Chat Assistant',
    chatSubtitle: 'Smart answers from data',
    chatPlaceholder: 'Ask me anything about your database...',
    sendMessage: 'Send',
    clearChat: 'Clear Chat',
    chatHistory: 'Chat History',
    noMessages: 'No messages yet. Start a conversation!',
    thinking: 'Thinking...',
    copyMessage: 'Copy',
    regenerateResponse: 'Regenerate',
    
    // Sources Page
    sourcesTitle: 'Data Sources',
    sourcesSubtitle: 'Manage your database connections',
    addNewSource: 'Add New Source',
    connectionName: 'Connection Name',
    host: 'Host',
    port: 'Port',
    database: 'Database',
    username: 'Username',
    password: 'Password',
    testConnection: 'Test Connection',
    saveConnection: 'Save Connection',
    deleteConnection: 'Delete Connection',
    connectionStatus: 'Status',
    active: 'Active',
    inactive: 'Inactive',
    lastUsed: 'Last Used',
    actions: 'Actions',
    edit: 'Edit',
    delete: 'Delete',
    connectAction: 'Connect',
    disconnect: 'Disconnect',
    noConnections: 'No connections found',
    createFirstConnection: 'Create your first connection',
    
      // Database Explorer
  sqlTitle: 'Database Explorer',
    sqlSubtitle: 'Explore and query your databases',
    queryEditor: 'Query Editor',
    runQuery: 'Run Query',
    clearQuery: 'Clear',
    saveQuery: 'Save Query',
    loadQuery: 'Load Query',
    queryHistory: 'Query History',
    results: 'Results',
    noResults: 'No results to display',
    executionTime: 'Execution time',
    rowsAffected: 'Rows affected',
    exportResults: 'Export Results',
    queryName: 'Query Name',
    saveQueryAs: 'Save Query As',
    
    // Settings Page
    settingsTitle: 'Settings',
    settingsSubtitle: 'Configure your application preferences',
    general: 'General',
    appearance: 'Appearance',
    language: 'Language',
    theme: 'Theme',
    light: 'Light',
    dark: 'Dark',
    auto: 'Auto',
    notifications: 'Notifications',
    emailNotifications: 'Email Notifications',
    pushNotifications: 'Push Notifications',
    security: 'Security',
    changePassword: 'Change Password',
    twoFactorAuth: 'Two-Factor Authentication',
    sessionTimeout: 'Session Timeout',
    dataManagement: 'Data',
    exportData: 'Export Data',
    importData: 'Import Data',
    clearData: 'Clear Data',
    about: 'About',
    version: 'Version',
    help: 'Help',
    support: 'Support',
    documentation: 'Documentation',
    
    // Database Sidebar
    tables: 'Tables',
    views: 'Views',
    procedures: 'Procedures',
    functions: 'Functions',
    schemas: 'Schemas',
    refresh: 'Refresh',
    searchTables: 'Search tables...',
    noTables: 'No tables found',
    tableName: 'Table Name',
    rowCount: 'Row Count',
    size: 'Size',
    lastModified: 'Last Modified',
    
    // Results Table
    noData: 'No data available',
    loadingData: 'Loading data...',
    rowsPerPage: 'Rows per page',
    of: 'of',
    previous: 'Previous',
    next: 'Next',
    first: 'First',
    last: 'Last',
    search: 'Search',
    filter: 'Filter',
    sort: 'Sort',
    
    // Common Actions
    save: 'Save',
    cancel: 'Cancel',
    close: 'Close',
    back: 'Back',
    submit: 'Submit',
    reset: 'Reset',
    confirm: 'Confirm',
    yes: 'Yes',
    no: 'No',
    ok: 'OK',
    
    // Messages
    loading: 'Loading...',
    error: 'Error',
    success: 'Success',
    warning: 'Warning',
    info: 'Information',
    connectionSuccess: 'Connection successful!',
    connectionFailed: 'Connection failed',
    saveSuccess: 'Saved successfully',
    saveFailed: 'Failed to save',
    deleteSuccess: 'Deleted successfully',
    deleteFailed: 'Failed to delete',
    queryExecuted: 'Query executed successfully',
    queryFailed: 'Query failed to execute',
    
    // Form Validation
    required: 'This field is required',
    invalidEmail: 'Please enter a valid email address',
    invalidUrl: 'Please enter a valid URL',
    minLength: 'Must be at least {min} characters',
    maxLength: 'Must be no more than {max} characters',
    passwordMismatch: 'Passwords do not match'
  },
  fr: {
    // Login Page
    loginTitle: 'Tableau de bord SPX AI',
    emailLabel: 'Email',
    emailPlaceholder: 'Votre adresse email',
    passwordLabel: 'Mot de passe',
    passwordPlaceholder: 'Votre mot de passe',
    loginButton: 'Se connecter',
    continueButton: 'Continuer',
    orSeparator: 'OU',
    continueWithGoogle: 'Continuer avec Google',
    continueWithMicrosoft: 'Continuer avec Microsoft',
    continueWithGitHub: 'Continuer avec GitHub',
    noAccountText: "Vous n'avez pas de compte ?",
    signUpLink: "S'inscrire",
    
    // Register Page
    registerTitle: 'Inscription au tableau de bord SPX AI',
    firstNameLabel: 'Prénom',
    firstNamePlaceholder: 'Votre prénom',
    lastNameLabel: 'Nom de famille',
    lastNamePlaceholder: 'Votre nom de famille',
    hasAccountText: 'Vous avez déjà un compte ?',
    signInLink: 'Se connecter',
    termsText: 'En créant un compte, vous acceptez les',
    termsLink: 'Conditions d\'utilisation',
    andText: 'et la',
    privacyLink: 'Politique de confidentialité',
    
    // Header
    dashboardTitle: 'Tableau de bord SPX AI',
    databaseExplorer: 'Explorateur de base de données',
    logout: 'Déconnexion',
    
    // Sidebar Navigation
    home: 'Accueil',
    dashboard: 'Tableau de bord',
    chat: 'Chat',
    sources: 'Sources',
    sql: 'Explorateur de base de données',
    settings: 'Paramètres',
    newConnection: 'Nouvelle connexion',
    
    // Welcome Page
    welcomeTitle: 'Bienvenue sur le tableau de bord SPX AI',
    welcomeSubtitle: 'Votre plateforme intelligente d\'exploration de bases de données',
    getStarted: 'Commencer',
    exploreDatabases: 'Explorer les bases de données',
    connectDatabase: 'Connecter une base de données',
    recentConnections: 'Connexions récentes',
    noRecentConnections: 'Aucune connexion récente',
    quickActions: 'Actions rapides',
    newQuery: 'Nouvelle requête',
    viewTables: 'Voir les tables',
    viewDashboards: 'Voir les tableaux de bord',
    exportDataAction: 'Exporter les données',
    createReports: 'Créer des rapports',
    allSystemsOnline: 'Tous les systèmes en ligne',
    recentActivity: 'Activité récente',
    teamMembers: 'Membres de l\'équipe',
    queriesToday: 'Requêtes aujourd\'hui',
    dashboards: 'Tableaux de bord',
    query: 'Requête',
    chart: 'Graphique',
    data: 'Données',
    connect: 'Connecter',
    view: 'Voir',
    startChat: 'Commencer le chat',
    create: 'Créer',
    
    // Chat Interface
    chatTitle: 'Assistant IA Chat',
    chatSubtitle: 'Réponses intelligentes à partir des données',
    chatPlaceholder: 'Demandez-moi n\'importe quoi sur votre base de données...',
    sendMessage: 'Envoyer',
    clearChat: 'Effacer le chat',
    chatHistory: 'Historique du chat',
    noMessages: 'Aucun message encore. Commencez une conversation !',
    thinking: 'Réflexion...',
    copyMessage: 'Copier',
    regenerateResponse: 'Régénérer',
    
    // Sources Page
    sourcesTitle: 'Sources de données',
    sourcesSubtitle: 'Gérez vos connexions de base de données',
    addNewSource: 'Ajouter une nouvelle source',
    connectionName: 'Nom de la connexion',
    host: 'Hôte',
    port: 'Port',
    database: 'Base de données',
    username: 'Nom d\'utilisateur',
    password: 'Mot de passe',
    testConnection: 'Tester la connexion',
    saveConnection: 'Sauvegarder la connexion',
    deleteConnection: 'Supprimer la connexion',
    connectionStatus: 'Statut',
    active: 'Actif',
    inactive: 'Inactif',
    lastUsed: 'Dernière utilisation',
    actions: 'Actions',
    edit: 'Modifier',
    delete: 'Supprimer',
    connectAction: 'Connecter',
    disconnect: 'Déconnecter',
    noConnections: 'Aucune connexion trouvée',
    createFirstConnection: 'Créez votre première connexion',
    
    // Database Explorer
    sqlTitle: 'Explorateur de base de données',
    sqlSubtitle: 'Explorez et interrogez vos bases de données',
    queryEditor: 'Éditeur de requêtes',
    runQuery: 'Exécuter la requête',
    clearQuery: 'Effacer',
    saveQuery: 'Sauvegarder la requête',
    loadQuery: 'Charger la requête',
    queryHistory: 'Historique des requêtes',
    results: 'Résultats',
    noResults: 'Aucun résultat à afficher',
    executionTime: 'Temps d\'exécution',
    rowsAffected: 'Lignes affectées',
    exportResults: 'Exporter les résultats',
    queryName: 'Nom de la requête',
    saveQueryAs: 'Sauvegarder la requête sous',
    
    // Settings Page
    settingsTitle: 'Paramètres',
    settingsSubtitle: 'Configurez vos préférences d\'application',
    general: 'Général',
    appearance: 'Apparence',
    language: 'Langue',
    theme: 'Thème',
    light: 'Clair',
    dark: 'Sombre',
    auto: 'Automatique',
    notifications: 'Notifications',
    emailNotifications: 'Notifications par email',
    pushNotifications: 'Notifications push',
    security: 'Sécurité',
    changePassword: 'Changer le mot de passe',
    twoFactorAuth: 'Authentification à deux facteurs',
    sessionTimeout: 'Délai d\'expiration de session',
    dataManagement: 'Données',
    exportData: 'Exporter les données',
    importData: 'Importer les données',
    clearData: 'Effacer les données',
    about: 'À propos',
    version: 'Version',
    help: 'Aide',
    support: 'Support',
    documentation: 'Documentation',
    
    // Database Sidebar
    tables: 'Tables',
    views: 'Vues',
    procedures: 'Procédures',
    functions: 'Fonctions',
    schemas: 'Schémas',
    refresh: 'Actualiser',
    searchTables: 'Rechercher des tables...',
    noTables: 'Aucune table trouvée',
    tableName: 'Nom de la table',
    rowCount: 'Nombre de lignes',
    size: 'Taille',
    lastModified: 'Dernière modification',
    
    // Results Table
    noData: 'Aucune donnée disponible',
    loadingData: 'Chargement des données...',
    rowsPerPage: 'Lignes par page',
    of: 'sur',
    previous: 'Précédent',
    next: 'Suivant',
    first: 'Premier',
    last: 'Dernier',
    search: 'Rechercher',
    filter: 'Filtrer',
    sort: 'Trier',
    
    // Common Actions
    save: 'Sauvegarder',
    cancel: 'Annuler',
    close: 'Fermer',
    back: 'Retour',
    submit: 'Soumettre',
    reset: 'Réinitialiser',
    confirm: 'Confirmer',
    yes: 'Oui',
    no: 'Non',
    ok: 'OK',
    
    // Messages
    loading: 'Chargement...',
    error: 'Erreur',
    success: 'Succès',
    warning: 'Avertissement',
    info: 'Information',
    connectionSuccess: 'Connexion réussie !',
    connectionFailed: 'Échec de la connexion',
    saveSuccess: 'Sauvegardé avec succès',
    saveFailed: 'Échec de la sauvegarde',
    deleteSuccess: 'Supprimé avec succès',
    deleteFailed: 'Échec de la suppression',
    queryExecuted: 'Requête exécutée avec succès',
    queryFailed: 'Échec de l\'exécution de la requête',
    
    // Form Validation
    required: 'Ce champ est requis',
    invalidEmail: 'Veuillez entrer une adresse email valide',
    invalidUrl: 'Veuillez entrer une URL valide',
    minLength: 'Doit contenir au moins {min} caractères',
    maxLength: 'Ne doit pas dépasser {max} caractères',
    passwordMismatch: 'Les mots de passe ne correspondent pas'
  }
};

const LanguageContext = createContext();

export const LanguageProvider = ({ children }) => {
  const [currentLanguage, setCurrentLanguage] = useState(() => {
    // Get language from localStorage or default to English
    const saved = localStorage.getItem('language');
    return saved && languages[saved] ? saved : 'en';
  });

  useEffect(() => {
    // Save language preference to localStorage
    localStorage.setItem('language', currentLanguage);
  }, [currentLanguage]);

  const t = (key) => {
    return translations[currentLanguage]?.[key] || translations.en[key] || key;
  };

  const changeLanguage = (lang) => {
    if (languages[lang]) {
      setCurrentLanguage(lang);
    }
  };

  return (
    <LanguageContext.Provider value={{ currentLanguage, t, changeLanguage }}>
      {children}
    </LanguageContext.Provider> 
  );
};

export const useLanguage = () => {
  const context = useContext(LanguageContext);
  if (!context) {
    throw new Error('useLanguage must be used within a LanguageProvider');
  }
  return context;
}; 

