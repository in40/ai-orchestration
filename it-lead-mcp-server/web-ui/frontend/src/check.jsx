import React from 'react';
import { createRoot } from 'react-dom/client';
import { ThemeProvider, createTheme, Paper, Typography, Box } from '@mui/material';
import ArtifactBlock from './components/ArtifactBlock';

const theme = createTheme();
const SHA = '3fa1c9d84b27e06f5a91c8d204be7f3619d0a5c8e42b7f90136da8c5b24e07f9';
const copy = () => {};

const Case = ({ title, children }) => (
  <Box sx={{ maxWidth: 600, mb: 4 }}>
    <Typography variant="caption" sx={{ letterSpacing: 1, textTransform: 'uppercase', color: '#78909c', fontWeight: 700 }}>{title}</Typography>
    <Paper elevation={8} sx={{ p: 0 }}>
      <Typography variant="h6" sx={{ px: 3, py: 2 }}>История задачи</Typography>
      <Box sx={{ px: 3, pb: 3 }}>
        <Typography variant="body2" color="textSecondary"><b>TASK-142</b> · android-app · release/2.4 · commit 8f3c21a</Typography>
        {children}
      </Box>
    </Paper>
  </Box>
);

createRoot(document.getElementById('root')).render(
  <ThemeProvider theme={theme}>
    <Box sx={{ p: 4 }}>
      <Case title="Основное состояние">
        <ArtifactBlock copyText={copy} artifact={{
          kind: 'binary', subtype: 'android-apk', filename: 'app-release.apk',
          url: '/artifacts/TASK-142/app-release.apk', sha256: SHA,
          size: 18374653, available: true }} />
      </Case>
      <Case title="Ошибка — 404, артефакты удалены">
        <ArtifactBlock copyText={copy} artifact={{
          kind: 'binary', subtype: 'android-apk', filename: 'app-release.apk',
          url: '/artifacts/TASK-137/app-release.apk', sha256: SHA,
          size: 17720114, available: false }} />
      </Case>
      <Case title="Пустое — artifact нет (web-задача)">
        <ArtifactBlock copyText={copy} artifact={null} />
        <Typography variant="body2" color="textSecondary" sx={{ mt: 2 }}>Как раньше — блок «Артефакт» не рендерится.</Typography>
      </Case>
    </Box>
  </ThemeProvider>
);
