# 第三方组件与模型来源

Windows 便携版包含运行时、第三方依赖及六个 ONNX 模型。源码仓库保留下载来源、许可文件和校验清单，文件名以发行包内的路径为准。

| 组件 | 来源和说明 |
| --- | --- |
| Python 3.14.6 x64 | [CPython Windows 嵌入版](https://www.python.org/downloads/release/python-3146/)。来源和原始包摘要见 [offline/SOURCES.txt](offline/SOURCES.txt)，随包附带 Python 许可文件。 |
| Python 依赖 | [运行依赖](requirements.txt) 和 [开发依赖](requirements-dev.txt)。便携版从 [wheel 清单](offline/manifest.json) 对应的本地安装包加载依赖，各包的许可随包分发。 |
| YuNet 人脸模型 | [OpenCV Zoo](https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet)，2023mar 版本，见 [MIT 许可](backend/assets/YuNet-LICENSE.txt)。 |
| RapidOCR / PaddleOCR | 检测、方向分类和识别三个模型。见 [PaddleOCR 许可](backend/assets/rapidocr/PaddleOCR-LICENSE) 和 [RapidOCR](https://github.com/RapidAI/RapidOCR)。 |
| 实体车牌检测 | [ModelScope DAMO ResNet-18](https://modelscope.cn/models/damo/cv_resnet18_license-plate-detection_damo)，见 [说明](backend/assets/plate/NOTICE.txt)、[许可](backend/assets/plate/LICENSE) 和 [转换脚本](scripts/export_plate.py)。 |
| 汽车车标检测 | [heyongxian/yolo11-car-logo](https://www.modelscope.cn/models/heyongxian/yolo11-car-logo)，使用 car_logo_exp4 的 best.pt，经 [导出脚本](scripts/export_car_logo.py) 输出类别 80 的位置和置信度。上游模型卡标注 Apache License 2.0。导出工具涉及 [Ultralytics](https://github.com/ultralytics/ultralytics)，便携版推理使用 ONNX Runtime。 |

[模型清单](backend/assets/manifest.json) 记录各模型来源与摘要。[完整运行资源清单](offline/runtime-files.json) 还包括嵌入版 Python 与离线安装包的逐文件 SHA-256。原始训练权重、训练数据及评估用的上游图片没有随包发布。

本项目为私有仓库，没有为项目源码指定开源许可证。第三方组件保留各自的许可与归属。
