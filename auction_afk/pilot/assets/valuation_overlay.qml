import QtQuick
import QtQuick.Window

Rectangle {
    id: card
    objectName: "auctionValuationOverlay"

    required property Window hud
    required property Item logBox
    required property string titleText
    required property string lowLabel
    required property string averageLabel
    required property string highLabel
    required property string bidCapLabel
    property string lowText
    property string averageText
    property string highText
    property string bidCapText
    property string basisText

    x: logBox.x
    readonly property real aboveLog: logBox.y + logBox.height * (1 - logBox.scale) - height * scale - 6
    y: aboveLog >= 0 ? aboveLog : Math.min(hud.height - height * scale, logBox.y + logBox.height + 6)
    width: logBox.width
    height: 80
    scale: logBox.scale
    transformOrigin: Item.TopLeft
    visible: y >= 0
    color: hud.panelBg
    border.color: hud.themeColor
    border.width: 1
    radius: 8
    clip: true

    Text {
        id: title
        x: 12
        y: 6
        color: card.hud.themeColor
        text: card.titleText
        font.family: card.hud.zhFont
        font.pixelSize: 14
        font.bold: true
    }

    Text {
        anchors.left: title.right
        anchors.leftMargin: 10
        anchors.right: parent.right
        anchors.rightMargin: 12
        anchors.baseline: title.baseline
        color: "#c9c9c9"
        text: card.basisText
        font.family: card.hud.zhFont
        font.pixelSize: 12
        elide: Text.ElideRight
    }

    Row {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.margins: 12
        y: 27
        spacing: 12

        Repeater {
            model: [
                [card.lowLabel, card.lowText],
                [card.averageLabel, card.averageText],
                [card.highLabel, card.highText],
                [card.bidCapLabel, card.bidCapText]
            ]

            Item {
                required property var modelData
                required property int index
                width: (parent.width - 3 * parent.spacing) / 4
                height: 45

                Text {
                    id: label
                    width: parent.width
                    color: "#e0e0e0"
                    text: parent.modelData[0]
                    font.family: card.hud.zhFont
                    font.pixelSize: 13
                    elide: Text.ElideRight
                }

                Text {
                    anchors.top: label.bottom
                    anchors.topMargin: 2
                    anchors.left: parent.left
                    anchors.right: parent.right
                    color: parent.index === 3 ? card.hud.themeColor : "white"
                    text: parent.modelData[1]
                    font.family: card.hud.monoFont
                    font.pixelSize: 22
                    font.bold: true
                    minimumPixelSize: 11
                    fontSizeMode: Text.HorizontalFit
                }
            }
        }
    }
}
