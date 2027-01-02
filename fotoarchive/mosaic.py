"""Periodic mosaic geometry. The same Qt selection model and delegate serve all layouts."""
from functools import lru_cache

from PySide6.QtCore import QModelIndex, QRect, QItemSelection
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QListView, QStyle, QStyleOptionViewItem


@lru_cache(maxsize=32)
def pattern(columns):
    # A two-row strip has one panoramic cover and a tall portrait. Alternate
    # their positions so that the eye can still follow the reading order.
    cells, lookup = [], {}
    for y in range(4):
        for x in range(columns):
            if (x,y) in lookup:
                continue
            w = h = 1
            if columns >= 3 and (y == 0 and x == 0 or y == 2 and x == columns-2):
                w = h = 2
            elif columns >= 5 and (y == 0 and x == columns-2 or y == 2 and x == 1):
                h = 2
            for j in range(h):
                for i in range(w):
                    lookup[x+i,y+j] = len(cells)
            cells.append((x,y,w,h))
    return cells,lookup


class Mosaic:
    def __init__(self,width,edge):
        self.width = max(1,width)
        self.columns = max(1, round(width/max(1,edge)))
        self.height = max(1,round(min(self.width/self.columns,edge*1.35)*.8))
        self.cells,self.lookup = pattern(self.columns)
        self.period = len(self.cells)

    def rect(self,row,offset):
        group,i = divmod(row,self.period)
        x,y,w,h = self.cells[i]
        l = x*self.width//self.columns
        return QRect(l,(4*group+y)*self.height-offset,
                     (x+w)*self.width//self.columns-l,h*self.height)

    def at(self,x,y):
        if not 0 <= x < self.width or y < 0:
            return -1
        col = ((x+1)*self.columns-1)//self.width
        group,r = divmod(y//self.height,4)
        return group*self.period+self.lookup[col,r]

    def rows(self,rect,offset,count):
        start = max(0,(rect.top()+offset)//(4*self.height))*self.period
        end = ((rect.bottom()+offset)//(4*self.height)+1)*self.period
        for row in range(start,min(count,end)):
            if self.rect(row,offset).intersects(rect):
                yield row

    def extent(self,count):
        if not count:
            return 0
        group,last = divmod(count-1,self.period)
        return (group*4+max(y+h for _,y,_,h in self.cells[:last+1]))*self.height


class MosaicView:
    mosaic = False

    def tile_geometry(self):
        return Mosaic(self.viewport().width(),self.itemDelegate().edge)

    def updateGeometries(self):
        if not self.mosaic or self.model() is None:
            return super().updateGeometries()
        m = self.tile_geometry()
        self.horizontalScrollBar().setRange(0,0)
        bar = self.verticalScrollBar()
        bar.setPageStep(self.viewport().height())
        bar.setSingleStep(max(1,m.height//6))
        maximum = max(0,m.extent(self.model().rowCount())-bar.pageStep())
        if self._reflow_anchor:
            maximum = max(maximum,self._append_range_floor or 0)
        bar.setRange(0,maximum)

    def indexAt(self,point):
        if not self.mosaic:
            return super().indexAt(point)
        if not self.viewport().rect().contains(point):
            return QModelIndex()
        row = self.tile_geometry().at(point.x(),point.y()+self.verticalScrollBar().value())
        return self.model().index(row)

    def visualRect(self,index):
        if not self.mosaic:
            return super().visualRect(index)
        if not index.isValid():
            return QRect()
        return self.tile_geometry().rect(index.row(),self.verticalScrollBar().value())

    def scrollTo(self,index,hint=QListView.EnsureVisible):
        if not self.mosaic:
            return super().scrollTo(index,hint)
        if not index.isValid():
            return
        self.updateGeometries()
        bar = self.verticalScrollBar()
        rect = self.visualRect(index)
        h = self.viewport().height()
        if hint == QListView.PositionAtCenter:
            dy = rect.center().y()-h//2
        elif hint == QListView.PositionAtTop or hint == QListView.EnsureVisible and rect.y()<0:
            dy = rect.y()
        elif hint == QListView.PositionAtBottom or rect.bottom()>=h:
            dy = rect.bottom()+1-h
        else:
            return
        bar.setValue(bar.value()+dy)

    def moveCursor(self,action,modifiers):
        if not self.mosaic:
            return super().moveCursor(action,modifiers)
        row = self.currentIndex().row()
        last = self.model().rowCount()-1
        if row < 0 or last < 0:
            return self.model().index(0)
        if action in (QListView.MoveHome,QListView.MoveEnd):
            return self.model().index(0 if action==QListView.MoveHome else last)
        if action in (QListView.MoveUp,QListView.MoveDown,QListView.MovePageUp,QListView.MovePageDown):
            rect = self.visualRect(self.currentIndex())
            y = {QListView.MoveUp:rect.top()-1,QListView.MoveDown:rect.bottom()+1,
                 QListView.MovePageUp:rect.center().y()-self.viewport().height(),
                 QListView.MovePageDown:rect.center().y()+self.viewport().height()}[action]
            row = self.tile_geometry().at(rect.center().x(),y+self.verticalScrollBar().value())
        else:
            row += -1 if action in (QListView.MovePrevious,QListView.MoveLeft) else 1
        return self.model().index(max(0,min(last,row)))

    def setSelection(self,rect,flags):
        if not self.mosaic:
            return super().setSelection(rect,flags)
        offset = self.verticalScrollBar().value()
        rows = self.tile_geometry().rows(rect.normalized(),offset,self.model().rowCount())
        selection = QItemSelection()
        first = previous = None
        for row in rows:
            if previous is None or row!=previous+1:
                if first is not None:
                    selection.select(self.model().index(first),self.model().index(previous))
                first = row
            previous = row
        if first is not None:
            selection.select(self.model().index(first),self.model().index(previous))
        self.selectionModel().select(selection,flags)

    def paintEvent(self,event):
        if not self.mosaic:
            return super().paintEvent(event)
        m = self.tile_geometry()
        option = QStyleOptionViewItem()
        self.initViewItemOption(option)
        painter = QPainter(self.viewport())
        try:
            offset = self.verticalScrollBar().value()
            for row in m.rows(event.rect(),offset,self.model().rowCount()):
                index = self.model().index(row)
                option.rect = m.rect(row,offset)
                if self.selectionModel().isSelected(index):
                    option.state |= QStyle.State_Selected
                else:
                    option.state &= ~QStyle.State_Selected
                self.itemDelegate().paint(painter,option,index)
        finally:
            painter.end()
