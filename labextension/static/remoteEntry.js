(() => {
  'use strict';

  function followSharedTrust(cell) {
    const { sharedModel } = cell;
    const isTrusted = () => sharedModel.getMetadata('trusted') === true;
    sharedModel.metadataChanged.connect(() => {
      if (!isTrusted()) {
        cell.trusted = false;
      }
    });
    sharedModel.changed.connect(() => {
      if (isTrusted()) {
        cell.trusted = true;
      }
    });
  }

  function followCodeCells(cells) {
    cells.filter(cell => cell.type === 'code').forEach(followSharedTrust);
  }

  const plugin = {
    id: 'hypernote:shared-trust',
    description: 'Keeps the trust of each open code cell equal to the shared document.',
    autoStart: true,
    activate: app => {
      app.docRegistry.addWidgetExtension('Notebook', {
        createNew: (panel, context) => {
          const { cells } = context.model;
          followCodeCells(Array.from(cells));
          cells.changed.connect((_, change) => followCodeCells(change.newValues));
        }
      });
    }
  };

  window._JUPYTERLAB = window._JUPYTERLAB || {};
  window._JUPYTERLAB.hypernote = {
    init: () => {},
    get: async () => () => ({ __esModule: true, default: plugin })
  };
})();
