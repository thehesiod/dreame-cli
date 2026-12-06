import warnings

# python-miio (pulled in by Tasshack's protocol module) emits a FutureWarning on import under Python 3.13+.
warnings.filterwarnings("ignore", category=FutureWarning, module="miio")
