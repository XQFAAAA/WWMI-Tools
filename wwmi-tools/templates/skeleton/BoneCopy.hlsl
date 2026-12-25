// WWMI Tools: extra bones (bone copy) for the merged skeleton.
//
// Runs on the pooled skeleton buffers right after WWMI SkeletonMerger has merged the bones of the
// previous frame, and after BoneMove.hlsl has rebuilt the modified original bones, so a copy source
// already carries its target accumulated deformation.
//
// Every bone of the merged skeleton is an accumulated deformation matrix (`global * inverse bind`,
// identity at bind pose) stored as 3 float4 rows:
//     row0 = (m00, m01, m02, tx)
//     row1 = (m10, m11, m12, ty)
//     row2 = (m20, m21, m22, tz)
//
// An accumulated deformation is decomposed into the parent accumulated deformation and the bone
// single deformation:
//     deformation = parent_deformation * single_deformation
//     single_deformation = parent_deformation^-1 * deformation
// An extra bone with a copy source repeats the source bone's single motion around its own rest
// transform, then inherits its own target parent accumulated deformation:
//     source_single = source_parent_deformation^-1 * source_deformation
//     bone_single = S * source_single * S^-1,  S = rest(target bone) * rest(target source)^-1
//     deformation' = parent_deformation' * bone_single
// An extra bone without a copy source keeps identity single deformation and repeats its parent
// deformation.
//
// When a global transform object is picked, all original bones already carry that transform when
// this shader runs. Using the same transform as the root base keeps extra bones in the same global
// space; the transform cancels in `source_parent_deformation^-1 * source_deformation` so the copied
// source single deformation is still extracted correctly.
//
// Entries of BoneCopy.buf are sorted parent first, so a copied bone chain is processed in
// parent-to-child order and each bone reads already rebuilt parent matrices.
//
// In Blender terms the bone is moved in edit mode, not in pose mode: the swing origin moves while
// the swing amplitude stays the same.

Buffer<float4> BoneMatrixTarget : register(t0); // R32G32B32A32_FLOAT, 3 float4 rows of rest transform per bone
Buffer<uint> BoneCopy : register(t1);           // R32_UINT, low 16 bits = index, high 16 bits = copy source
Buffer<uint> BoneParentTarget : register(t2);   // R32_UINT, parent index inside the modified skeleton
Buffer<float4> BoneGlobalTransform : register(t3); // R32G32B32A32_FLOAT, 3 rows of picked object transform
RWBuffer<float4> MergedSkeleton : register(u6); // R32G32B32A32_FLOAT, 3 float4 rows of deformation per bone

Texture1D<float4> IniParams : register(t120);

// Number of entries in BoneCopy.buf
#define EntryCount IniParams[1].x
// Number of original bones present in the merged skeleton buffer
#define OriginalBoneCount IniParams[2].x
// Merged skeleton buffer holds 1024 bones
#define BoneIndexLimit 1024

static const float3x3 Identity3x3 = {1, 0, 0, 0, 1, 0, 0, 0, 1};


struct AffineTransform
{
    float3x3 rotation;
    float3 translation;
};


AffineTransform IdentityTransform()
{
    AffineTransform transform;
    transform.rotation = Identity3x3;
    transform.translation = float3(0, 0, 0);
    return transform;
}

AffineTransform LoadTransform(Buffer<float4> buffer, uint bone_index)
{
    uint offset = bone_index * 3;
    float4 row0 = buffer[offset];
    float4 row1 = buffer[offset + 1];
    float4 row2 = buffer[offset + 2];

    AffineTransform transform;
    transform.rotation = float3x3(row0.xyz, row1.xyz, row2.xyz);
    transform.translation = float3(row0.w, row1.w, row2.w);
    return transform;
}

AffineTransform LoadBone(uint bone_index)
{
    uint offset = bone_index * 3;
    float4 row0 = MergedSkeleton[offset];
    float4 row1 = MergedSkeleton[offset + 1];
    float4 row2 = MergedSkeleton[offset + 2];

    AffineTransform transform;
    transform.rotation = float3x3(row0.xyz, row1.xyz, row2.xyz);
    transform.translation = float3(row0.w, row1.w, row2.w);
    return transform;
}

void StoreBone(uint bone_index, AffineTransform transform)
{
    uint offset = bone_index * 3;
    MergedSkeleton[offset] = float4(transform.rotation[0], transform.translation.x);
    MergedSkeleton[offset + 1] = float4(transform.rotation[1], transform.translation.y);
    MergedSkeleton[offset + 2] = float4(transform.rotation[2], transform.translation.z);
}

AffineTransform Multiply(AffineTransform a, AffineTransform b)
{
    AffineTransform result;
    result.rotation = mul(a.rotation, b.rotation);
    result.translation = mul(a.rotation, b.translation) + a.translation;
    return result;
}

// Bone matrices may carry the skeleton scale, so a proper 3x3 inverse is used instead of assuming
// an orthonormal rotation
float3x3 InverseRotation(float3x3 rotation)
{
    float3 c0 = cross(rotation[1], rotation[2]);
    float3 c1 = cross(rotation[2], rotation[0]);
    float3 c2 = cross(rotation[0], rotation[1]);
    float determinant = dot(rotation[0], c0);
    if (abs(determinant) < 1e-8)
    {
        // Bone data is missing, fall back to no rotation
        return Identity3x3;
    }
    return transpose(float3x3(c0, c1, c2)) / determinant;
}

AffineTransform Invert(AffineTransform transform)
{
    AffineTransform result;
    result.rotation = InverseRotation(transform.rotation);
    result.translation = -mul(result.rotation, transform.translation);
    return result;
}

// `frame * transform * frame^-1`, i.e. the given transform expressed in another rest frame
AffineTransform Conjugate(AffineTransform transform, AffineTransform frame)
{
    return Multiply(Multiply(frame, transform), Invert(frame));
}


[numthreads(1, 1, 1)]
void main(uint3 thread_id : SV_DispatchThreadID)
{
    uint entry_count = (uint)EntryCount;
    uint original_bone_count = (uint)OriginalBoneCount;
    AffineTransform global_transform = LoadTransform(BoneGlobalTransform, 0);

    // Entries are sorted parent first, so extra bone parents are already rebuilt
    for (uint entry_id = 0; entry_id < entry_count; entry_id++)
    {
        uint packed_entry = BoneCopy[entry_id];
        uint bone_index = packed_entry & 0xFFFF;
        uint source_index = packed_entry >> 16;
        if (bone_index >= BoneIndexLimit)
        {
            continue;
        }

        uint parent_index = BoneParentTarget[bone_index];
        AffineTransform parent_deformation = global_transform;
        if (parent_index < BoneIndexLimit)
        {
            parent_deformation = LoadBone(parent_index);
        }

        // Without a copy source the bone has identity single deformation and repeats its parent
        AffineTransform bone_deformation = parent_deformation;
        if (source_index < BoneIndexLimit)
        {
            // Decompose source accumulated deformation into source parent accumulated deformation
            // and source single deformation
            uint source_parent_index = BoneParentTarget[source_index];
            AffineTransform source_parent_deformation = global_transform;
            if (source_parent_index < original_bone_count && source_parent_index < BoneIndexLimit)
            {
                source_parent_deformation = LoadBone(source_parent_index);
            }
            AffineTransform source_deformation = LoadBone(source_index);
            AffineTransform source_single_deformation =
                Multiply(Invert(source_parent_deformation), source_deformation);

            // Rest frame of the source bone re-expressed as the rest frame of the extra bone
            AffineTransform frame = Multiply(LoadTransform(BoneMatrixTarget, bone_index),
                                             Invert(LoadTransform(BoneMatrixTarget, source_index)));
            AffineTransform bone_single_deformation = Conjugate(source_single_deformation, frame);
            bone_deformation = Multiply(parent_deformation, bone_single_deformation);
        }

        StoreBone(bone_index, bone_deformation);
        DeviceMemoryBarrier();
    }
}
