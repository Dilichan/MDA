import QtQuick
import QtQuick.Effects
import themes

/*
    Иконка по имени: картинка из набора оформления, если она там есть,
    иначе глиф шрифта.

    Единственное место, где иконка превращается в пиксели. Поэтому набор
    может заменить хоть одну иконку, хоть все сразу, а разметка страниц об
    этом не знает.

    Перекрашивание включается набором (`icons.recolor`). Для одноцветных
    контурных иконок оно нужно: иначе иконка не потемнеет в светлой теме и
    не станет красной у кнопки удаления. Для многоцветных — выключается,
    и файл рисуется как нарисован.
*/
Item {
    id: root

    property string name: ""
    property int size: Theme.iconSize
    property color color: Theme.textMuted

    readonly property string file: Icons.source(name)
    readonly property bool empty: name === ""
    readonly property bool recolorAvailable: GraphicsInfo.api !== GraphicsInfo.Software

    implicitWidth: size
    implicitHeight: size
    visible: !empty

    Text {
        textFormat: Text.PlainText
        anchors.fill: parent
        visible: root.file === "" && !root.empty
        text: Icons.glyph(root.name)
        font.family: Icons.family
        font.pixelSize: root.size
        color: root.color
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter

    }

    Image {
        id: picture
        anchors.fill: parent
        // Картинка не показывается напрямую, когда её красит эффект: иначе
        // поверх перекрашенной копии просвечивал бы исходный файл.
        // На программном renderer MultiEffect не работает. Показываем
        // исходный файл без перекраски вместо невидимой иконки.
        visible: root.file !== "" && (!Icons.recolor || !root.recolorAvailable)
        source: root.file
        // Растр берётся с запасом: иконку могут показать на экране со
        // 150-процентным масштабом, и вписанный впритык SVG будет мылить.
        sourceSize.width: root.size * 3
        sourceSize.height: root.size * 3
        fillMode: Image.PreserveAspectFit
        smooth: true
        mipmap: true
        asynchronous: true
    }

    MultiEffect {
        anchors.fill: picture
        source: picture
        visible: root.file !== "" && Icons.recolor && root.recolorAvailable
        colorization: 1.0
        colorizationColor: root.color
    }
}
