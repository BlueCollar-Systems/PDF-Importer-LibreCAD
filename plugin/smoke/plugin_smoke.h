// SPDX-License-Identifier: GPL-2.0-or-later
#ifndef BC_PLUGIN_SMOKE_H
#define BC_PLUGIN_SMOKE_H

#include <QString>
#include <QLineEdit>
#include <QWidget>

// Match the stock dock's Qt class, object name and direct-child filter.
class QG_BlockWidget : public QWidget {
    Q_OBJECT
public:
    explicit QG_BlockWidget(QWidget *parent) : QWidget(parent), filter(this) {
        setObjectName(QStringLiteral("Block"));
    }
    QLineEdit filter;
};

// Stands in for QC_ApplicationWindow: exposes the same public slot the plugin
// uses to open the converted DXF.
class FakeLibreCadWindow : public QWidget {
    Q_OBJECT
public:
    QG_BlockWidget blockList{this};
    QString openedPath;
    QString filterDuringOpen;
public slots:
    void slotFileOpen(const QString &fileName) {
        openedPath = fileName;
        filterDuringOpen = blockList.filter.text();
    }
};

#endif
