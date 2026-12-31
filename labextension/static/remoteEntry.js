(() => {
  'use strict';

  function trustWhenRun(cell) {
    cell.sharedModel.changed.connect(sharedModel => {
      if (cell.outputs.length === 0 && sharedModel.getMetadata('trusted') === true) {
        cell.trusted = true;
      }
    });
  }

  function followCodeCells(cells) {
    cells.filter(cell => cell.type === 'code').forEach(trustWhenRun);
  }

  const plugin = {
    id: 'hypernote:shared-trust',
    description: 'Trusts an open code cell when a run on the server has cleared and trusted it.',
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
