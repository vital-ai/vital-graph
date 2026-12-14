import { lazy, Suspense } from 'react';
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { initThemeMode, Spinner } from 'flowbite-react';
import { ThemeInit } from '../.flowbite-react/init';
import { AuthProvider } from './contexts/AuthContext';
import { WebSocketProvider } from './contexts/WebSocketContext';
import { ChangeNotificationProvider } from './contexts/ChangeNotificationContext';
import { ToastProvider } from './contexts/ToastContext';
import ToastContainer from './components/ToastContainer';
import WebSocketManager from './components/WebSocketManager';
import TopLoader from './components/TopLoader';
import ScrollToTop from './components/ScrollToTop';
import ErrorBoundary from './components/ErrorBoundary';
import ProtectedRoute from './components/auth/ProtectedRoute';
import Layout from './components/Layout';

// Lazy-loaded pages for code-splitting
const Login = lazy(() => import('./pages/Login'));
const Home = lazy(() => import('./pages/Home'));
const Spaces = lazy(() => import('./pages/Spaces'));
const SpaceDetail = lazy(() => import('./pages/SpaceDetail'));
const Users = lazy(() => import('./pages/Users'));
const UserDetail = lazy(() => import('./pages/UserDetail'));
const Files = lazy(() => import('./pages/Files'));
const FileDetail = lazy(() => import('./pages/FileDetail'));
const FileUpload = lazy(() => import('./pages/FileUpload'));
const Graphs = lazy(() => import('./pages/Graphs'));
const GraphDetail = lazy(() => import('./pages/GraphDetail'));
const KGTypes = lazy(() => import('./pages/KGTypes'));
const KGTypeDetail = lazy(() => import('./pages/KGTypeDetail'));
const KGPrototypes = lazy(() => import('./pages/KGPrototypes'));
const KGPrototypeDetail = lazy(() => import('./pages/KGPrototypeDetail'));
const GraphObjects = lazy(() => import('./pages/GraphObjects'));
const KGEntities = lazy(() => import('./pages/KGEntities'));
const KGFrames = lazy(() => import('./pages/KGFrames'));
const ObjectDetail = lazy(() => import('./pages/ObjectDetail'));
const KGEntityDetail = lazy(() => import('./pages/KGEntityDetail'));
const KGFrameDetail = lazy(() => import('./pages/KGFrameDetail'));
const KGRelationDetail = lazy(() => import('./pages/KGRelationDetail'));
const SearchResultDetail = lazy(() => import('./pages/SearchResultDetail'));
const Triples = lazy(() => import('./pages/Triples'));
const SPARQL = lazy(() => import('./pages/SPARQL'));
const Data = lazy(() => import('./pages/Data'));
const DataImportDetail = lazy(() => import('./pages/DataImportDetail'));
const DataExportDetail = lazy(() => import('./pages/DataExportDetail'));
const FuzzyMappingDetail = lazy(() => import('./pages/FuzzyMappingDetail'));
const SearchMappingDetail = lazy(() => import('./pages/SearchMappingDetail'));
const VectorIndexDetail = lazy(() => import('./pages/VectorIndexDetail'));
const FtsIndexDetail = lazy(() => import('./pages/FtsIndexDetail'));
const SemanticSearch = lazy(() => import('./pages/SemanticSearch'));
const IndexMappings = lazy(() => import('./pages/IndexMappings'));
const Indexes = lazy(() => import('./pages/Indexes'));
const GeoShapes = lazy(() => import('./pages/GeoShapes'));
const ApiKeys = lazy(() => import('./pages/ApiKeys'));
const Admin = lazy(() => import('./pages/Admin'));
const AuditLog = lazy(() => import('./pages/AuditLog'));
const EntityRegistry = lazy(() => import('./pages/EntityRegistry'));
const EntityRegistryDetail = lazy(() => import('./pages/EntityRegistryDetail'));
const RegistryMetadata = lazy(() => import('./pages/RegistryMetadata'));
const AgentRegistry = lazy(() => import('./pages/AgentRegistry'));
const AgentRegistryDetail = lazy(() => import('./pages/AgentRegistryDetail'));
const KGRelations = lazy(() => import('./pages/KGRelations'));
const KGDocuments = lazy(() => import('./pages/KGDocuments'));
const KGDocumentDetail = lazy(() => import('./pages/KGDocumentDetail'));
const KGQueryBuilder = lazy(() => import('./pages/KGQueryBuilder'));
const GraphVisualization = lazy(() => import('./pages/GraphVisualization'));
const NotFound = lazy(() => import('./pages/NotFound'));

const PageLoader = () => (
  <>
    <TopLoader />
    <div className="flex justify-center items-center min-h-[60vh]">
      <Spinner size="xl" />
    </div>
  </>
);

// Initialize theme mode
initThemeMode();

export default function App() {
  return (
    <ErrorBoundary>
    <ThemeInit />
    <AuthProvider>
      <WebSocketProvider>
        <ToastProvider>
        <WebSocketManager />
        <BrowserRouter>
          <ScrollToTop />
          <ChangeNotificationProvider>
            <Suspense fallback={<PageLoader />}>
            <Routes>
          {/* Public routes */}
          <Route path="/login" element={<Login />} />
          
          {/* Protected routes - must be authenticated */}
          <Route element={<ProtectedRoute />}>
            <Route element={<Layout />}>
              <Route path="/" element={<Home />} />
              <Route path="/spaces" element={<Spaces />} />
              <Route path="/users" element={<Users />} />
              <Route path="/data" element={<Navigate to="/data/import" replace />} />
              <Route path="/sparql" element={<SPARQL />} />
              
              {/* Base selection screens */}
              <Route path="/graphs" element={<Graphs />} />
              <Route path="/objects" element={<Navigate to="/objects/graphobjects" replace />} />
              <Route path="/objects/graphobjects" element={<GraphObjects />} />
              <Route path="/objects/kgentities" element={<KGEntities />} />
              <Route path="/objects/kgframes" element={<KGFrames />} />
              <Route path="/objects/kgrelations" element={<KGRelations />} />
              <Route path="/objects/kgdocuments" element={<KGDocuments />} />
              <Route path="/files" element={<Files />} />
              <Route path="/triples" element={<Triples />} />
              <Route path="/kg-types" element={<KGTypes />} />
              <Route path="/kg-types/new" element={<KGTypeDetail />} />
              <Route path="/kg-types/:kgTypeId" element={<KGTypeDetail />} />
              <Route path="/kg-prototypes" element={<KGPrototypes />} />
              <Route path="/kg-prototypes/:kind" element={<KGPrototypeDetail />} />
              <Route path="/kg-query-builder" element={<KGQueryBuilder />} />
              
              {/* Hierarchical routes */}
              <Route path="/space/:spaceId/graphs" element={<Graphs />} />
              <Route path="/space/:spaceId/graph/:graphId/objects" element={<Navigate to="graphobjects" replace />} />
              <Route path="/space/:spaceId/graph/:graphId/objects/graphobjects" element={<GraphObjects />} />
              <Route path="/space/:spaceId/graph/:graphId/objects/kgentities" element={<KGEntities />} />
              <Route path="/space/:spaceId/graph/:graphId/objects/kgframes" element={<KGFrames />} />
              <Route path="/space/:spaceId/graph/:graphId/objects/kgrelations" element={<KGRelations />} />
              <Route path="/space/:spaceId/graph/:graphId/objects/kgdocuments" element={<KGDocuments />} />
              <Route path="/space/:spaceId/graph/:graphId/kgdocuments" element={<KGDocuments />} />
              <Route path="/space/:spaceId/graph/:graphId/files" element={<Files />} />
              <Route path="/space/:spaceId/graph/:graphId/triples" element={<Triples />} />
              <Route path="/space/:spaceId/graph/:graphId/kg-types" element={<KGTypes />} />
              <Route path="/space/:spaceId/kg-types" element={<KGTypes />} />
              
              {/* Creation routes */}
              <Route path="/space/:spaceId/graph/new" element={<GraphDetail />} />
              <Route path="/space/:spaceId/graph/:graphId/file/new" element={<FileUpload />} />
              
              {/* Data routes */}
              <Route path="/data/import" element={<Data />} />
              <Route path="/data/export" element={<Data />} />
              <Route path="/data/import/new" element={<DataImportDetail />} />
              <Route path="/data/import/:importId" element={<DataImportDetail />} />
              <Route path="/data/export/new" element={<DataExportDetail />} />
              <Route path="/data/export/:exportId" element={<DataExportDetail />} />
              
              {/* Admin routes */}
              <Route path="/api-keys" element={<ApiKeys />} />
              <Route path="/admin" element={<Admin />} />
              <Route path="/audit-log" element={<AuditLog />} />
              <Route path="/entity-registry" element={<EntityRegistry />} />
              <Route path="/entity-registry/:entityId" element={<EntityRegistryDetail />} />
              <Route path="/registry-metadata" element={<RegistryMetadata />} />
              <Route path="/agent-registry" element={<AgentRegistry />} />
              <Route path="/agent-registry/:agentId" element={<AgentRegistryDetail />} />
              
              {/* Visualization */}
              <Route path="/visualization" element={<GraphVisualization />} />

              {/* Semantic Indexes routes */}
              <Route path="/semantic-search" element={<SemanticSearch />} />
              <Route path="/index-mappings" element={<IndexMappings />} />
              <Route path="/indexes" element={<Indexes />} />
              <Route path="/geo-shapes" element={<GeoShapes />} />
              <Route path="/space/:spaceId/index-mappings/:mappingId" element={<SearchMappingDetail />} />
              <Route path="/space/:spaceId/fuzzy-mappings/:mappingId" element={<FuzzyMappingDetail />} />
              <Route path="/space/:spaceId/indexes/vector/:indexName" element={<VectorIndexDetail />} />
              <Route path="/space/:spaceId/indexes/fts/:indexName" element={<FtsIndexDetail />} />

              {/* Detail routes */}
              <Route path="/space/:id" element={<SpaceDetail />} />
              <Route path="/space/:spaceId/graph/:graphId" element={<GraphDetail />} />
              <Route path="/space/:spaceId/graph/:graphId/object/:objectId" element={<ObjectDetail />} />
              <Route path="/space/:spaceId/graph/:graphId/entity/:entityId" element={<KGEntityDetail />} />
              <Route path="/space/:spaceId/graph/:graphId/search-result/:subjectUri" element={<SearchResultDetail />} />
              <Route path="/space/:spaceId/graph/:graphId/frame/:frameId" element={<KGFrameDetail />} />
              <Route path="/space/:spaceId/graph/:graphId/relation/:relationId" element={<KGRelationDetail />} />
              <Route path="/space/:spaceId/graph/:graphId/kg-types/new" element={<KGTypeDetail />} />
              <Route path="/space/:spaceId/graph/:graphId/kg-types/:kgTypeId" element={<KGTypeDetail />} />
              <Route path="/space/:spaceId/kg-types/new" element={<KGTypeDetail />} />
              <Route path="/space/:spaceId/kg-types/:kgTypeId" element={<KGTypeDetail />} />
              <Route path="/space/:spaceId/graph/:graphId/objects/new" element={<ObjectDetail />} />
              <Route path="/space/:spaceId/graph/:graphId/objects/:objectId" element={<ObjectDetail />} />
              <Route path="/space/:spaceId/graph/:graphId/document/:documentId" element={<KGDocumentDetail />} />
              <Route path="/space/:spaceId/graph/:graphId/file/:fileId" element={<FileDetail />} />
              <Route path="/user/:id" element={<UserDetail />} />
            </Route>
          </Route>
          
          {/* 404 */}
          <Route path="*" element={<NotFound />} />
            </Routes>
            </Suspense>
          </ChangeNotificationProvider>
        </BrowserRouter>
        <ToastContainer />
        </ToastProvider>
      </WebSocketProvider>
    </AuthProvider>
    </ErrorBoundary>
  );
}
