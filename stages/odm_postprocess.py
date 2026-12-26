import os

from modules import io
from modules import log
from modules import types
from modules.utils import copy_paths, get_processing_results_paths
from modules.ogctiles import build_3dtiles
from modules.gltf import obj2glb

class ODMPostProcess(types.ODM_Stage):
    writes = ["3d_tiles",
              "odm_texturing/odm_textured_model_geo*.glb",
              "odm_texturing_25d/odm_textured_model_geo*.glb"]

    def process(self, args, outputs):
        tree = outputs['tree']
        reconstruction = outputs['reconstruction']

        log.INFO("Post Processing")

        if args.gltf:
            textured_model = os.path.join(tree.odm_texturing, tree.odm_textured_model_obj)
            textured_model_25d = os.path.join(tree.odm_25dtexturing, tree.odm_textured_model_obj)
            
            if os.path.isfile(textured_model) and not args.skip_3dmodel:
                input_obj = textured_model
            elif os.path.isfile(textured_model_25d):
                input_obj = textured_model_25d
            else:
                input_obj = textured_model
            
            odm_textured_model_glb = os.path.join(os.path.dirname(input_obj), tree.odm_textured_model_glb)

            if not os.path.exists(odm_textured_model_glb) or self.rerun():
                log.INFO("Generating glTF Binary")
                try:
                    obj2glb(input_obj, odm_textured_model_glb, rtc=reconstruction.get_proj_offset(), _info=log.INFO)
                except Exception as e:
                    log.WARNING(str(e))

        if getattr(args, '3d_tiles'):
            build_3dtiles(args, tree, reconstruction, self.rerun(), split=outputs['large'])

        if args.copy_to:
            # The copies lie outside the project, so they stay until there are
            # new results. After a stop they may be older ones or partial.
            replace = self.rerun() or (self.journal is not None and self.journal.discards)
            try:
                copy_paths([os.path.join(args.project_path, p) for p in get_processing_results_paths()], args.copy_to, replace)
            except Exception as e:
                log.WARNING("Cannot copy to %s: %s" % (args.copy_to, str(e)))

