"""Small vector controls, painted sharply at the current screen scale."""
from PySide6.QtCore import QRectF, QPointF, Qt
from PySide6.QtGui import QColor, QIcon, QIconEngine, QPainter, QPen, QPixmap, QPalette
from PySide6.QtWidgets import QApplication


def draw_symbol(painter,name,rect,color):
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.translate(rect.x(),rect.y())
    painter.scale(rect.width()/24,rect.height()/24)
    painter.setPen(QPen(color,1.7,Qt.SolidLine,Qt.RoundCap,Qt.RoundJoin))
    painter.setBrush(Qt.NoBrush)
    def line(x1,y1,x2,y2):
        painter.drawLine(QPointF(x1,y1),QPointF(x2,y2))
    if name in ('previous','next'):
        direction=-1 if name=='previous' else 1
        line(5,12,19,12)
        line(12+direction*7,12,12+direction*1,6)
        line(12+direction*7,12,12+direction*1,18)
    elif name in ('sidebar','details','table'):
        painter.drawRoundedRect(QRectF(3,3,18,18),2,2)
        if name=='table':
            line(3,9,21,9)
        else:
            x=9 if name=='sidebar' else 15
            line(x,3,x,21)
    elif name=='books':
        for x in (4,8,12):
            line(x,5,x,20)
        line(16,6,20,20)
    elif name=='pick':
        painter.drawRoundedRect(QRectF(10,3,11,18),2,2)
        line(6,5,6,19)
        line(2,7,2,17)
    elif name=='more':
        painter.setBrush(color)
        for x in (5,12,19):
            painter.drawEllipse(QPointF(x,12),1,1)
    elif name=='filters':
        for x,y in [(8,5),(16,12),(11,19)]:
            line(3,y,x-2,y)
            line(x+2,y,21,y)
            painter.drawEllipse(QPointF(x,y),2,2)
    elif name=='search':
        painter.drawEllipse(QPointF(10,10),7.5,7.5)
        line(16,16,21,21)
    elif name=='sort':
        line(7,4,7,20)
        line(3,16,7,20)
        line(11,16,7,20)
        for i in range(3):
            line(12,5+i*4,21-i*3,5+i*4)
    elif name=='place':
        painter.drawEllipse(QPointF(12,9),2.6,2.6)
        painter.drawArc(QRectF(4,1,16,16),-30*16,240*16)
        line(5,13,12,22)
        line(19,13,12,22)
    elif name=='people':
        painter.drawEllipse(QPointF(9,8),4.5,4.5)
        painter.drawArc(QRectF(2,13,14,16),0,180*16)
        painter.drawArc(QRectF(12,4,8,8),-70*16,140*16)
        painter.drawArc(QRectF(12,13,10,14),0,80*16)
    elif name=='process':
        painter.drawArc(QRectF(2,2,20,20),40*16,300*16)
        painter.setBrush(color)
        painter.drawEllipse(QPointF(12,12),2,2)
    elif name=='folder':
        painter.drawRoundedRect(QRectF(2,6,20,14),2,2)
        line(3,6,3,4)
        line(3,4,10,4)
        line(10,4,12,6)
    elif name in ('minus','plus'):
        line(5,12,19,12)
        if name=='plus':
            line(12,5,12,19)
    elif name=='mosaic':
        for box in ((2,3,11,11),(16,3,6,6),(16,12,6,9),(2,17,11,4)):
            painter.drawRoundedRect(QRectF(*box),1,1)
    elif name=='pin':
        line(7,3,17,3)
        line(8,3,8,10)
        line(16,3,16,10)
        line(8,10,5,14)
        line(16,10,19,14)
        line(5,14,19,14)
        line(12,14,12,22)
    elif name=='fit':
        for x,y,sx,sy in ((3,3,1,1),(21,3,-1,1),(3,21,1,-1),(21,21,-1,-1)):
            line(x,y,x+sx*5,y);line(x,y,x,y+sy*5)
        painter.drawRect(QRectF(8,8,8,8))
    elif name=='actual':
        painter.drawEllipse(QRectF(2,2,16,16));line(16,16,22,22)
        font=painter.font();font.setPixelSize(8);font.setBold(True);painter.setFont(font)
        painter.drawText(QRectF(2,2,16,16),Qt.AlignCenter,'1:1')
    elif name=='original':
        line(13,3,21,3);line(21,3,21,11);line(21,3,11,13)
        line(8,5,3,5);line(3,5,3,21);line(3,21,19,21);line(19,21,19,16)
    elif name in ('collection','add_collection'):
        painter.drawRoundedRect(QRectF(3,6,18,15),2,2)
        line(6,3,18,3)
        if name=='add_collection':
            line(8,13.5,16,13.5)
            line(12,9.5,12,17.5)
        else:
            line(4,18,9,13)
            line(9,13,16,20)
            painter.drawEllipse(QRectF(14,9,3,3))
    elif name=='trash':
        line(3,6,21,6)
        line(9,3,15,3)
        line(5,6,6,21)
        line(6,21,18,21)
        line(18,21,19,6)
        line(10,10,10,17)
        line(14,10,14,17)
    elif name=='stack':
        painter.drawRoundedRect(QRectF(3,9,16,12),1.5,1.5)
        line(6,5,21,5);line(21,5,21,17);line(9,2,21,2)
    elif name=='collapse':
        line(5,9,12,16);line(12,16,19,9)
    painter.restore()


class SymbolEngine(QIconEngine):
    def __init__(self,name):
        super().__init__()
        self.name=name

    def clone(self):
        return SymbolEngine(self.name)

    def paint(self,painter,rect,mode,state):
        palette=QApplication.palette()
        color=palette.color(QPalette.Disabled if mode==QIcon.Disabled else QPalette.Active,QPalette.ButtonText)
        draw_symbol(painter,self.name,QRectF(rect).adjusted(1,1,-1,-1),color)

    def pixmap(self,size,mode,state):
        pixmap=QPixmap(size);pixmap.fill(Qt.transparent)
        painter=QPainter(pixmap)
        self.paint(painter,pixmap.rect(),mode,state)
        painter.end()
        return pixmap


def symbol_icon(name):
    return QIcon(SymbolEngine(name))
